"""
LLM integration (Google Gemini, via the Gemini Developer API) for:
  1. Pre-visit summary: symptoms -> urgency level, chief complaint, suggested questions
  2. Post-visit summary: clinical notes + prescription -> patient-friendly summary

Design notes (see README / design write-up for full reasoning):
  - Failures (timeouts, API errors, rate limits, malformed JSON, safety blocks) must NEVER
    break booking/notes flow. On failure we return a clearly-marked fallback dict with
    `llm_failed: True`, so the doctor/patient still get *something* useful and the frontend
    can show a "summary unavailable, view raw notes" banner rather than a broken page.
  - Output shape is enforced by Gemini's native structured output (`response_schema`) rather
    than by asking the model nicely for JSON. Decoding is constrained to the schema, so the
    markdown-fence-stripping workaround is no longer needed.
  - Both calls sit in a synchronous request path (booking confirmation / note submission), so
    the client carries a hard per-request timeout and the retry loop is deadline-bounded.
    We would rather degrade to the fallback than hold a request open.
  - The Gemini free tier is rate limited (low double-digit RPM). 429 is therefore a routine
    outcome rather than an exceptional one — hence the bounded backoff below.
"""
import json
import logging
import random
import time
from typing import Literal, Optional

from google import genai
from google.genai import errors, types
from pydantic import BaseModel

from app.config import get_settings

logger = logging.getLogger("llm_service")
settings = get_settings()

_client: Optional[genai.Client] = None


def get_client() -> Optional[genai.Client]:
    global _client
    if not settings.GEMINI_API_KEY:
        return None
    if _client is None:
        _client = genai.Client(
            api_key=settings.GEMINI_API_KEY,
            # HttpOptions.timeout is in MILLISECONDS.
            http_options=types.HttpOptions(
                timeout=int(settings.LLM_TIMEOUT_SECONDS * 1000)
            ),
        )
    return _client


# --------------------------------------------------------------------------------------
# Response schemas
#
# These are handed to Gemini as `response_schema`, which constrains decoding to the shape
# below. Note `urgency_level` is a Literal over exactly the values of models.UrgencyLevel —
# that is what stops booking_router's UrgencyLevel(...) coercion from being a coin flip.
# --------------------------------------------------------------------------------------
class PreVisitSummary(BaseModel):
    urgency_level: Literal["Low", "Medium", "High"]
    chief_complaint: str
    suggested_questions: list[str]


class Medication(BaseModel):
    """One prescribed drug, in machine-usable form.

    `medication_schedule` below is the human-readable rendering shown to the patient; this
    is the structured twin that scheduler.schedule_reminders_from_summary() turns into
    MedicationReminder rows. Keeping both means the reminder job never has to re-parse
    prose, which is where prescription handling usually breaks.
    """
    name: str
    dose: str
    frequency_per_day: int
    duration_days: int


class PostVisitSummary(BaseModel):
    summary: str
    medication_schedule: list[str]
    medications: list[Medication]
    follow_up_steps: list[str]


SYSTEM_INSTRUCTION = (
    "You are a clinical documentation assistant for a primary-care appointment system. "
    "You do not diagnose and you do not give medical advice. You restate, structure, and "
    "simplify information that a patient or clinician has already provided. Write plainly "
    "and avoid jargon. Never invent clinical detail that is not present in the input."
)

PRE_VISIT_PROMPT = """Read the patient's described symptoms and produce a triage-oriented summary.

- urgency_level: how soon this warrants clinical attention. Use "High" for red-flag symptoms
  (e.g. chest pain, difficulty breathing, severe or uncontrolled bleeding, sudden neurological
  deficits), "Low" for routine, mild, or long-standing minor complaints, and "Medium" otherwise.
- chief_complaint: one short sentence naming the primary problem.
- suggested_questions: exactly 3 questions the doctor should ask at the visit.

Symptoms: {symptoms}"""

POST_VISIT_PROMPT = """Rewrite these clinical notes as a summary the patient can understand.

- summary: 3-5 sentences explaining what the visit found, in plain language, no jargon.
- medication_schedule: one human-readable entry per medication, each stating the name, dose,
  frequency, and duration. Use only medications that appear in the prescription. If there are
  none, return an empty list.
- medications: the same medications in structured form, one object each, with frequency_per_day
  and duration_days as integers. This drives automated reminders, so it must contain exactly the
  same drugs as medication_schedule and no others. If a frequency or duration is not stated in
  the prescription, use 1 and 1 respectively rather than guessing a clinical value.
- follow_up_steps: concrete next steps for the patient.

Clinical notes: {notes}
Prescription: {prescription}"""


# Clinical free text trips content filters more often than you would expect — symptom
# descriptions routinely touch self-harm, injury, and anatomical/sexual-health language.
# A blocked response is indistinguishable from an outage to the patient, so we relax to
# BLOCK_ONLY_HIGH rather than accept spurious blocks on legitimate medical input.
SAFETY_SETTINGS = [
    types.SafetySetting(category=category, threshold=types.HarmBlockThreshold.BLOCK_ONLY_HIGH)
    for category in (
        types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
        types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
        types.HarmCategory.HARM_CATEGORY_HARASSMENT,
        types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
    )
]

FALLBACK_PRE_VISIT = {
    "urgency_level": "Medium",
    "chief_complaint": "Automated summary unavailable — please review raw symptom text below.",
    "suggested_questions": [],
    "llm_failed": True,
}

FALLBACK_POST_VISIT = {
    "summary": "Automated summary unavailable right now. Please refer to the doctor's raw notes and prescription below.",
    "medication_schedule": [],
    # Empty on failure by design: we would rather schedule NO reminders than schedule
    # guessed ones. The prescription text is still stored and visible to the patient.
    "medications": [],
    "follow_up_steps": [],
    "llm_failed": True,
}

# 429 = rate limited (routine on the free tier). 5xx = transient upstream fault.
_RETRYABLE_CODES = {429, 500, 502, 503, 504}


def _extract(response: types.GenerateContentResponse, schema: type[BaseModel]) -> Optional[dict]:
    """Pull a validated dict out of a Gemini response, or None if it is unusable."""
    candidate = (response.candidates or [None])[0]
    finish_reason = getattr(candidate, "finish_reason", None) if candidate else None
    if finish_reason is not None and str(finish_reason).rsplit(".", 1)[-1] != "STOP":
        # MAX_TOKENS here almost always means thinking tokens ate the output budget —
        # raise LLM_MAX_OUTPUT_TOKENS rather than shortening the prompt.
        logger.warning(f"Gemini finished with reason={finish_reason}; output may be incomplete")

    # Preferred path: the SDK already validated the payload against `schema`.
    try:
        parsed = response.parsed
        if isinstance(parsed, schema):
            return parsed.model_dump()
    except Exception as e:  # malformed payload; fall through to the manual path
        logger.warning(f"Gemini structured-output parsing failed, falling back to raw text: {e}")

    raw = response.text
    if not raw:
        logger.error(
            f"Gemini returned no text (blocked or truncated). "
            f"finish_reason={finish_reason} prompt_feedback={response.prompt_feedback}"
        )
        return None

    try:
        return schema.model_validate_json(raw).model_dump()
    except Exception:
        try:
            # Last resort: accept unvalidated JSON so a shape drift degrades to partial
            # data rather than to nothing at all. Callers use .get() throughout.
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                logger.warning("Gemini JSON did not match schema; passing through unvalidated")
                return loaded
        except json.JSONDecodeError:
            pass
    logger.error(f"Gemini returned unparsable JSON: {raw[:300]}")
    return None


def _call_llm(prompt: str, schema: type[BaseModel]) -> Optional[dict]:
    client = get_client()
    if client is None:
        logger.warning("LLM call skipped: GEMINI_API_KEY not configured")
        return None

    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=schema,
        safety_settings=SAFETY_SETTINGS,
        # Gemini 3.x models think by default and thinking tokens count against this budget,
        # so it needs far more headroom than the raw JSON payload alone would suggest.
        max_output_tokens=settings.LLM_MAX_OUTPUT_TOKENS,
        temperature=0.2,
    )

    deadline = time.monotonic() + settings.LLM_TOTAL_DEADLINE_SECONDS
    for attempt in range(1, settings.LLM_MAX_ATTEMPTS + 1):
        try:
            response = client.models.generate_content(
                model=settings.LLM_MODEL,
                contents=prompt,
                config=config,
            )
            return _extract(response, schema)

        except errors.APIError as e:
            code = getattr(e, "code", None)
            message = getattr(e, "message", str(e))
            if code not in _RETRYABLE_CODES or attempt == settings.LLM_MAX_ATTEMPTS:
                logger.error(f"Gemini API error (code={code}, attempt={attempt}): {message}")
                return None

            backoff = min(2 ** (attempt - 1), 4) + random.uniform(0, 0.4)
            if time.monotonic() + backoff >= deadline:
                logger.error(
                    f"Gemini API error (code={code}); deadline exhausted after {attempt} attempt(s)"
                )
                return None
            logger.warning(
                f"Gemini API error (code={code}, attempt={attempt}); retrying in {backoff:.1f}s"
            )
            time.sleep(backoff)

        except Exception as e:
            logger.error(f"Unexpected LLM error: {e}")
            return None

    return None


def generate_pre_visit_summary(symptoms: str) -> dict:
    result = _call_llm(PRE_VISIT_PROMPT.format(symptoms=symptoms), PreVisitSummary)
    return result if result is not None else dict(FALLBACK_PRE_VISIT)


def generate_post_visit_summary(notes: str, prescription: str) -> dict:
    result = _call_llm(
        POST_VISIT_PROMPT.format(notes=notes, prescription=prescription),
        PostVisitSummary,
    )
    return result if result is not None else dict(FALLBACK_POST_VISIT)

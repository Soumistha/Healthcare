"""
Run once to create the first admin account (there's no public /register/admin endpoint
by design — admins shouldn't be self-service).

Usage:
    cd backend
    python -m app.seed_admin
"""
import getpass
from app.database import SessionLocal, Base, engine
from app import models, auth


def main():
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        email = input("Admin email: ").strip()
        if db.query(models.User).filter_by(email=email).first():
            print("A user with that email already exists.")
            return
        full_name = input("Admin full name: ").strip()
        password = getpass.getpass("Admin password: ")

        user = models.User(
            email=email,
            hashed_password=auth.hash_password(password),
            full_name=full_name,
            role=models.Role.admin,
        )
        db.add(user)
        db.commit()
        print(f"Admin user '{email}' created.")
    finally:
        db.close()


if __name__ == "__main__":
    main()

"""Create the demo accounts and one sample class.

Nothing here ships a known password. Each account gets a password from the
environment when one is supplied, and a freshly generated one otherwise, which
is printed once and never stored anywhere else.
"""
import os
import secrets
import sys

from app import create_app
from models import db, User, Class, Enrollment


def demo_password(env_var):
    configured = os.environ.get(env_var, "").strip()
    if configured:
        return configured, False
    return secrets.token_urlsafe(12), True


def add_account(username, role, name, email, env_var, student_id=None, generated=None):
    password, fresh = demo_password(env_var)
    user = User(username=username, role=role, name=name, email=email, student_id=student_id)
    user.set_password(password)
    db.session.add(user)
    db.session.flush()
    if fresh:
        generated.append((username, password))
    return user


def init_demo():
    if os.environ.get("RENDER") or os.environ.get("PUPSCAN_ENV") == "production":
        sys.exit(
            "Refusing to create demo accounts in a production environment. "
            "This script is for a local database only."
        )
    app = create_app()
    with app.app_context():
        db.create_all()
        if User.query.filter_by(username="admin").first():
            print("Demo accounts already exist; nothing to do.")
            return
        generated = []
        add_account("admin", "Administrator", "Campus Administrator",
                    "admin@pup.edu.ph", "PUPSCAN_DEMO_ADMIN_PASSWORD")
        instructor = add_account("instructor", "Instructor", "Professor Miggy",
                                 "instructor@pup.edu.ph", "PUPSCAN_DEMO_INSTRUCTOR_PASSWORD")
        student = add_account("student", "Student", "Demo Student",
                              "student@pup.edu.ph", "PUPSCAN_DEMO_STUDENT_PASSWORD",
                              student_id="2024-00124")
        cls = Class(
            code="IT 203",
            name="Web Development",
            section="BSIT 3-1",
            year_level="3rd Year",
            room="Room 204",
            schedule="Mon & Wed · 10:00 AM",
            instructor_id=instructor.id,
        )
        db.session.add(cls)
        db.session.flush()
        db.session.add(Enrollment(user_id=student.id, class_id=cls.id))
        db.session.commit()
        print("Demo accounts and clearly-labeled demo records created.")
        if generated:
            print("Passwords generated for this run. They are shown once and stored nowhere:")
            for username, password in generated:
                print(f"  {username}: {password}")
        print("Set PUPSCAN_DEMO_ADMIN_PASSWORD (and the instructor and student equivalents)")
        print("to choose your own instead.")
        print("Database is ready.")


if __name__ == "__main__":
    init_demo()

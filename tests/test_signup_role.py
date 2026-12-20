import io
import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import User

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def signup_payload(**overrides):
    data = {
        "name": "Maria Santos",
        "username": "msantos",
        "email": "msantos@example.com",
        "password": "password1",
        "student_id": "2026-00001",
        "agree_to_policy": True,
    }
    data.update(overrides)
    return data


class SignupRoleTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
        self.client = app.test_client()

    def test_role_instructor_is_ignored(self):
        response = self.client.post("/api/signup", json=signup_payload(role="Instructor"))
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        with app.app_context():
            user = User.query.filter_by(username="msantos").one()
            self.assertEqual(user.role, "Student")

    def test_role_administrator_is_ignored(self):
        response = self.client.post("/api/signup", json=signup_payload(role="Administrator"))
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        with app.app_context():
            self.assertEqual(
                User.query.filter_by(username="msantos").one().role, "Student"
            )

    def test_no_role_still_creates_a_student(self):
        response = self.client.post("/api/signup", json=signup_payload())
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        with app.app_context():
            self.assertEqual(
                User.query.filter_by(username="msantos").one().role, "Student"
            )

    def test_signup_screen_has_no_role_choice(self):
        with io.open(os.path.join(REPO, "public", "static", "app.js"), encoding="utf-8") as handle:
            source = handle.read()
        self.assertNotIn("signupRole", source)
        self.assertNotIn("<select name=\"role\"", source.split("function renderSignup")[1].split("function ")[0])
        self.assertIn("Instructor accounts are added by an administrator", source)


if __name__ == "__main__":
    unittest.main()

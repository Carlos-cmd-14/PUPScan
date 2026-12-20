import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from auth import LEGAL_POLICY_VERSION
from models import LegalConsent, User


class EmailValidationTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            admin = User(username="admin", role="Administrator", name="Admin")
            admin.set_password("password1")
            db.session.add(admin)
            db.session.commit()
        self.client = app.test_client()

    def signup_data(self, email):
        # Signup only makes student accounts now, so a student ID is required.
        return {
            "name": "Test Student",
            "username": "test-student",
            "email": email,
            "student_id": "2026-00009",
            "password": "password1",
            "agree_to_policy": True,
        }

    def login_admin(self):
        response = self.client.post("/api/login", json={
            "username": "admin", "password": "password1",
        })
        self.assertEqual(response.status_code, 200)
        return self.client.post(
            "/api/legal-consent", json={"agree_to_policy": True}
        )

    def test_signup_requires_standard_email(self):
        for email in ("", "not-an-email", "name@example", "name @example.com"):
            with self.subTest(email=email):
                response = self.client.post(
                    "/api/signup", json=self.signup_data(email)
                )
                self.assertEqual(response.status_code, 400)

    def test_signup_accepts_standard_email(self):
        response = self.client.post(
            "/api/signup", json=self.signup_data("miggy@example.com")
        )

        self.assertEqual(response.status_code, 201)
        with app.app_context():
            consent = LegalConsent.query.filter_by(
                user_id=response.json["user"]["id"],
                policy_version=LEGAL_POLICY_VERSION,
            ).one()
            self.assertIsNotNone(consent.accepted_at)

    def test_signup_requires_policy_agreement(self):
        data = self.signup_data("miggy@example.com")
        data["agree_to_policy"] = False

        response = self.client.post("/api/signup", json=data)

        self.assertEqual(response.status_code, 400)
        self.assertIn("agree", response.json["error"].lower())

    def test_existing_user_records_policy_agreement_once(self):
        login = self.client.post("/api/login", json={
            "username": "admin", "password": "password1",
        })
        self.assertFalse(login.json["policy_accepted"])

        blocked = self.client.get("/api/users")
        self.assertEqual(blocked.status_code, 403)
        self.assertIn("accept", blocked.json["error"].lower())

        rejected = self.client.post("/api/legal-consent", json={"agree_to_policy": False})
        self.assertEqual(rejected.status_code, 400)

        accepted = self.client.post("/api/legal-consent", json={"agree_to_policy": True})
        self.assertEqual(accepted.status_code, 200)
        self.assertTrue(self.client.get("/api/session").json["policy_accepted"])
        self.assertEqual(self.client.get("/api/users").status_code, 200)

    def test_legal_documents_are_public(self):
        for path, heading in (
            ("/data-policy", "Data Policy"),
            ("/terms", "Terms and Conditions"),
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(heading, response.get_data(as_text=True))

    def test_admin_creation_requires_standard_email(self):
        self.login_admin()
        data = self.signup_data("")
        data["username"] = "managed-instructor"
        data["email"] = "invalid"

        response = self.client.post("/api/users", json=data)

        self.assertEqual(response.status_code, 400)

    def test_admin_creation_requires_student_id_for_students(self):
        self.login_admin()
        data = {
            "role": "Student",
            "name": "Test Student",
            "username": "test-student",
            "email": "student@example.com",
            "password": "password1",
        }

        response = self.client.post("/api/users", json=data)

        self.assertEqual(response.status_code, 400)
        self.assertIn("Student ID", response.json["error"])

    def test_admin_cannot_clear_email_on_update(self):
        self.login_admin()
        create_response = self.client.post("/api/users", json={
            **self.signup_data("miggy@example.com"),
            "role": "Instructor",
            "username": "managed-instructor",
        })
        self.assertEqual(create_response.status_code, 201)

        response = self.client.put(
            f"/api/users/{create_response.json['id']}",
            json={"email": ""},
        )

        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()

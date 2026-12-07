import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import User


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
        return {
            "role": "Instructor",
            "name": "Test Instructor",
            "username": "test-instructor",
            "email": email,
            "password": "password1",
        }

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

    def test_admin_creation_requires_standard_email(self):
        self.client.post("/api/login", json={
            "username": "admin", "password": "password1",
        })
        data = self.signup_data("")
        data["username"] = "managed-instructor"
        data["email"] = "invalid"

        response = self.client.post("/api/users", json=data)

        self.assertEqual(response.status_code, 400)

    def test_admin_cannot_clear_email_on_update(self):
        self.client.post("/api/login", json={
            "username": "admin", "password": "password1",
        })
        create_response = self.client.post("/api/users", json={
            **self.signup_data("miggy@example.com"),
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

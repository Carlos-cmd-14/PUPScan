import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import User


class SecurityHeaderTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
        self.client = app.test_client()

    def test_api_and_page_responses_carry_the_same_policy(self):
        for path in ("/api/session", "/", "/data-policy"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff", path)
            self.assertEqual(response.headers.get("X-Frame-Options"), "DENY", path)
            self.assertEqual(response.headers.get("Referrer-Policy"), "same-origin", path)
            policy = response.headers.get("Content-Security-Policy", "")
            self.assertIn("frame-ancestors 'none'", policy, path)
            self.assertIn("object-src 'none'", policy, path)
            self.assertIn("default-src 'self'", policy, path)

    def test_no_hsts_on_plain_http(self):
        response = self.client.get("/api/session")
        self.assertIsNone(response.headers.get("Strict-Transport-Security"))


class LoginThrottleTests(unittest.TestCase):
    def setUp(self):
        # Limits are exempted while app.testing is set, so this class turns it
        # off to exercise the throttle the way production sees it.
        app.config.update(TESTING=False, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            for username, student_id in (("throttle-repeat", "2023-9001"),
                                         ("throttle-target", "2023-9002"),
                                         ("bystander", "2023-9003")):
                user = User(username=username, role="Student", name=username.title(),
                            student_id=student_id)
                user.set_password("password1")
                db.session.add(user)
            db.session.commit()
        self.client = app.test_client()

    def test_repeated_failures_for_one_account_are_throttled(self):
        codes = []
        for _ in range(11):
            response = self.client.post("/api/login", json={
                "username": "throttle-repeat", "password": "wrong-password",
            })
            codes.append(response.status_code)
        self.assertEqual(codes[:10], [401] * 10)
        self.assertEqual(codes[10], 429)

    def test_another_account_from_the_same_address_is_not_throttled(self):
        for _ in range(10):
            self.client.post("/api/login", json={
                "username": "throttle-target", "password": "wrong-password",
            })
        response = self.client.post("/api/login", json={
            "username": "bystander", "password": "wrong-password",
        })
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()

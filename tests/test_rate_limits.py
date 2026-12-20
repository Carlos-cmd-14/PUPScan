"""Who the rate limiter charges a request to.

Behind Render every request arrives from the proxy's socket address. If limits
key on that, the whole campus shares one bucket and the first busy minute locks
everyone out. These tests pin the two halves of the fix: separate users and
separate forwarded addresses must not share a limit, and one user must still
meet one.
"""
import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from extensions import forwarded_client_address, limiter, rate_limit_key
from models import User


def make_user(username, role="Student"):
    user = User(username=username, role=role, name=username.title())
    user.set_password("password1")
    db.session.add(user)
    db.session.flush()
    return user


def login(client, username, forwarded_for=None):
    headers = {}
    if forwarded_for:
        headers["X-Forwarded-For"] = forwarded_for
    response = client.post("/api/login", json={"username": username, "password": "password1"},
                           headers=headers)
    assert response.status_code == 200, response.json
    consent = client.post("/api/legal-consent", json={"agree_to_policy": True}, headers=headers)
    assert consent.status_code == 200, consent.json


class RateLimitKeyTests(unittest.TestCase):
    def setUp(self):
        # Limits are off while TESTING is on, so they are switched back on here.
        self.previous_testing = app.config.get("TESTING", False)
        app.config.update(TESTING=False, WTF_CSRF_ENABLED=False)
        limiter.reset()
        with app.app_context():
            db.drop_all()
            db.create_all()
            make_user("student1")
            make_user("student2")
            db.session.commit()

    def tearDown(self):
        limiter.reset()
        app.config.update(TESTING=self.previous_testing)
        with app.app_context():
            db.session.remove()

    def client_for(self, username, forwarded_for=None):
        client = app.test_client()
        login(client, username, forwarded_for)
        return client

    # -- the forwarded address is the one the proxy wrote, not the client's

    def test_the_last_forwarded_entry_is_used(self):
        with app.test_request_context(headers={
            "X-Forwarded-For": "203.0.113.9, 10.0.0.4, 198.51.100.7",
        }):
            self.assertEqual(forwarded_client_address(), "198.51.100.7")

    def test_the_socket_address_is_the_fallback(self):
        with app.test_request_context(headers={}, environ_base={"REMOTE_ADDR": "192.0.2.5"}):
            self.assertEqual(forwarded_client_address(), "192.0.2.5")

    # -- separate clients do not share a bucket

    def test_different_forwarded_addresses_do_not_share_a_limit(self):
        burst = 120
        for index in range(4):
            client = app.test_client()
            address = "198.51.100.%d" % (10 + index)
            for _ in range(burst):
                response = client.get("/api/csrf", headers={"X-Forwarded-For": address})
                self.assertEqual(response.status_code, 200, (index, response.status_code))
        self.assertEqual(burst * 4, 480)

    def test_one_address_still_meets_the_ceiling(self):
        # The app shell is deliberately generous; everything behind it is not.
        client = app.test_client()
        address = "198.51.100.99"
        codes = [client.get("/api/classes", headers={"X-Forwarded-For": address}).status_code
                 for _ in range(210)]
        self.assertIn(429, codes)
        self.assertNotEqual(codes[0], 429)

    def test_two_users_behind_one_address_do_not_trip_each_other(self):
        first = self.client_for("student1", "203.0.113.50")
        second = self.client_for("student2", "203.0.113.50")
        for _ in range(60):
            self.assertEqual(first.get("/api/dashboard", headers={"X-Forwarded-For": "203.0.113.50"}).status_code, 200)
            self.assertEqual(second.get("/api/dashboard", headers={"X-Forwarded-For": "203.0.113.50"}).status_code, 200)

    def test_one_user_hammering_is_stopped_and_the_other_keeps_working(self):
        noisy = self.client_for("student1", "203.0.113.51")
        quiet = self.client_for("student2", "203.0.113.51")
        codes = [noisy.get("/api/dashboard", headers={"X-Forwarded-For": "203.0.113.51"}).status_code
                 for _ in range(210)]
        self.assertIn(429, codes)
        self.assertEqual(quiet.get("/api/dashboard", headers={"X-Forwarded-For": "203.0.113.51"}).status_code, 200)

    def test_a_hundred_students_behind_one_address_can_load_the_app(self):
        # A class on campus wifi shares one address. Each student loads the page,
        # its two scripts and the two calls the first paint makes, before anyone
        # signs in. That is six requests each, six hundred from one address.
        address = "203.0.113.120"
        client = app.test_client()
        for _ in range(100):
            self.assertEqual(client.get("/", headers={"X-Forwarded-For": address}).status_code, 200)
            for path in ("/static/app.js", "/static/styles.css", "/api/csrf", "/api/session"):
                response = client.get(path, headers={"X-Forwarded-For": address})
                self.assertNotEqual(response.status_code, 429, path)

    def test_the_shell_ceiling_still_exists(self):
        # Generous is not unlimited: the same address cannot pull the shell forever.
        address = "203.0.113.121"
        client = app.test_client()
        codes = [client.get("/api/csrf", headers={"X-Forwarded-For": address}).status_code
                 for _ in range(3100)]
        self.assertIn(429, codes)

    def test_the_login_endpoint_stays_tight_for_one_address(self):
        client = app.test_client()
        address = "203.0.113.77"
        codes = [client.post("/api/login",
                             json={"username": "student1", "password": "wrong-password"},
                             headers={"X-Forwarded-For": address}).status_code
                 for _ in range(12)]
        self.assertIn(429, codes)
        self.assertEqual(codes[0], 401)


if __name__ == "__main__":
    unittest.main()

import hashlib
import os
import unittest
from datetime import date, datetime, timedelta

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import AttendanceSession, Class, QRToken, User


class SessionLifecycleTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            instructor = User(
                username="instructor", role="Instructor", name="Test Instructor",
            )
            instructor.set_password("password1")
            db.session.add(instructor)
            db.session.flush()
            class_ = Class(
                code="IT 101", name="Computing", section="BSIT 1-1",
                year_level="1st Year", instructor_id=instructor.id,
            )
            db.session.add(class_)
            db.session.commit()
            self.class_id = class_.id
        self.client = app.test_client()
        login = self.client.post("/api/login", json={
            "username": "instructor", "password": "password1",
        })
        self.assertEqual(login.status_code, 200)
        consent = self.client.post(
            "/api/legal-consent", json={"agree_to_policy": True}
        )
        self.assertEqual(consent.status_code, 200)

    def test_session_runs_until_instructor_ends_it(self):
        create_response = self.client.post("/api/sessions", json={
            "class_id": self.class_id,
            "title": "Prototype attendance",
            "session_date": date.today().isoformat(),
            "late_threshold_minutes": 15,
        })
        self.assertEqual(create_response.status_code, 201)
        session_id = create_response.json["id"]

        start_response = self.client.post(f"/api/sessions/{session_id}/start", json={})
        self.assertEqual(start_response.status_code, 200)
        self.assertIsNotNone(start_response.json["expires_at"])

        session = self.client.get("/api/sessions").json[0]
        self.assertEqual(session["status"], "active")
        self.assertIsNone(session["end_time"])
        self.assertNotIn("start_time", session)
        self.assertNotIn("duration_minutes", session)
        with app.app_context():
            qr = QRToken.query.filter_by(session_id=session_id, active=True).one()
            self.assertGreater(qr.expires_at, datetime.utcnow())
            self.assertLess(qr.expires_at, datetime.utcnow() + timedelta(hours=1))

        end_response = self.client.post(f"/api/sessions/{session_id}/end", json={})
        self.assertEqual(end_response.status_code, 200)
        ended_session = self.client.get("/api/sessions").json[0]
        self.assertEqual(ended_session["status"], "ended")
        self.assertIsNotNone(ended_session["end_time"])

    def test_instructor_can_rotate_the_code_explicitly(self):
        create_response = self.client.post("/api/sessions", json={
            "class_id": self.class_id,
            "title": "Prototype attendance",
            "session_date": date.today().isoformat(),
            "late_threshold_minutes": 15,
        })
        session_id = create_response.json["id"]
        start_response = self.client.post(f"/api/sessions/{session_id}/start", json={})
        old_token_hash = hashlib.sha256(start_response.json["token"].encode()).hexdigest()

        refresh_response = self.client.post(f"/api/sessions/{session_id}/qr", json={})

        self.assertEqual(refresh_response.status_code, 200)
        self.assertTrue(refresh_response.json["qr"].startswith("data:image/png;base64,"))
        with app.app_context():
            active_tokens = QRToken.query.filter_by(session_id=session_id, active=True).all()
            old_token = QRToken.query.filter_by(
                session_id=session_id,
                token_hash=old_token_hash,
            ).one()
            self.assertEqual(len(active_tokens), 1)
            self.assertFalse(old_token.active)
            self.assertEqual(
                db.session.get(AttendanceSession, session_id).status,
                "active",
            )


if __name__ == "__main__":
    unittest.main()

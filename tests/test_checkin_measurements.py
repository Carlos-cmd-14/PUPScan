"""The numbers a student sees on the result card.

The card shows a distance, a margin and a gap count. Each of those has to be a
value the system actually stored: a check-in that never captured a location must
report None, not a zero that looks like a measurement.
"""
import importlib
import os
import unittest
from datetime import date

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import (
    AttendanceLocationCheck, AttendanceRecord, Class, Enrollment, User,
)

pupscan_app = importlib.import_module("app")

CAMPUS_LOCATION = {"latitude": 14.699749, "longitude": 121.0821838, "accuracy": 5}
# About 100 m north of the campus centre, with a 12 m margin.
NEARBY_LOCATION = {"latitude": 14.700649, "longitude": 121.0821838, "accuracy": 12}


def make_user(username, role, student_id=None):
    user = User(username=username, role=role, name=username.title(), student_id=student_id)
    user.set_password("password1")
    db.session.add(user)
    db.session.flush()
    return user


def login(client, username):
    response = client.post("/api/login", json={"username": username, "password": "password1"})
    assert response.status_code == 200, response.json
    consent = client.post("/api/legal-consent", json={"agree_to_policy": True})
    assert consent.status_code == 200, consent.json


class MeasurementTestBase(unittest.TestCase):
    def setUp(self):
        app.config.update(
            TESTING=True, WTF_CSRF_ENABLED=False, PUBLIC_BASE_URL="",
            GEOFENCE_RADIUS_METERS=100.0,
            PULSE_CHALLENGE_TTL_SECONDS=180, PULSE_FLASH_MS=350,
            PULSE_TOLERANCE_MS=180, PULSE_MIN_INTERVALS=3, PULSE_MAX_ATTEMPTS=5,
        )
        with app.app_context():
            db.drop_all()
            db.create_all()
            self.instructor = make_user("instructor", "Instructor")
            self.student = make_user("student1", "Student", "2023-0001")
            self.class_ = Class(
                code="IT 101", name="Computing", section="BSIT 1-1",
                year_level="1st Year", room="Room 204", instructor_id=self.instructor.id,
            )
            db.session.add(self.class_)
            db.session.flush()
            db.session.add(Enrollment(
                class_id=self.class_.id, user_id=self.student.id, active=True, status="approved",
            ))
            db.session.commit()
            self.class_id = self.class_.id
        self.instructor_client = app.test_client()
        login(self.instructor_client, "instructor")

    def start_session(self, pulse_enabled=False):
        created = self.instructor_client.post("/api/sessions", json={
            "class_id": self.class_id,
            "title": "Attendance",
            "session_date": date.today().isoformat(),
            "late_threshold_minutes": 15,
            "pulse_enabled": pulse_enabled,
        })
        self.assertEqual(created.status_code, 201, created.json)
        session_id = created.json["id"]
        started = self.instructor_client.post(f"/api/sessions/{session_id}/start", json={})
        self.assertEqual(started.status_code, 200, started.json)
        return session_id, started.json["token"]

    def student_client(self):
        client = app.test_client()
        login(client, "student1")
        return client

    def issue_challenge(self, session_id):
        response = self.instructor_client.post(f"/api/sessions/{session_id}/pulse/start", json={})
        self.assertEqual(response.status_code, 200, response.json)
        return response.json


class ScanMeasurementTests(MeasurementTestBase):
    def test_a_check_in_reports_the_stored_distance_and_margin(self):
        _, token = self.start_session()
        response = self.student_client().post("/api/attendance/scan", json={
            "token": token, "location": NEARBY_LOCATION,
        })
        self.assertEqual(response.status_code, 200, response.json)
        payload = response.json
        self.assertEqual(payload["accuracy_meters"], 12.0)
        self.assertEqual(payload["radius_meters"], 100.0)
        self.assertEqual(payload["location_result"], "uncertain")
        self.assertGreater(payload["distance_meters"], 90)
        self.assertLess(payload["distance_meters"], 110)
        self.assertEqual(payload["session"]["class"], "Computing")
        self.assertEqual(payload["session"]["section"], "BSIT 1-1")
        self.assertTrue(payload["recorded_at"])

    def test_a_check_in_without_a_location_reports_no_distance(self):
        _, token = self.start_session()
        response = self.student_client().post("/api/attendance/scan", json={"token": token})
        self.assertEqual(response.status_code, 200, response.json)
        payload = response.json
        self.assertIsNone(payload["distance_meters"])
        self.assertIsNone(payload["accuracy_meters"])
        self.assertEqual(payload["location_result"], "unavailable")
        self.assertEqual(payload["status"], "Pending review")

    def test_the_distance_matches_what_was_stored(self):
        _, token = self.start_session()
        payload = self.student_client().post("/api/attendance/scan", json={
            "token": token, "location": NEARBY_LOCATION,
        }).json
        with app.app_context():
            stored = AttendanceLocationCheck.query.one()
            self.assertAlmostEqual(payload["distance_meters"], round(stored.distance_meters, 1))
            self.assertAlmostEqual(payload["accuracy_meters"], round(stored.accuracy_meters, 1))


class PulseMeasurementTests(MeasurementTestBase):
    def check_in(self, token):
        response = self.student_client().post("/api/attendance/scan", json={
            "token": token, "location": CAMPUS_LOCATION,
        })
        self.assertEqual(response.status_code, 200, response.json)
        return response.json

    def test_a_matching_rhythm_reports_every_gap_matched(self):
        session_id, token = self.start_session(pulse_enabled=True)
        challenge = self.issue_challenge(session_id)
        self.check_in(token)
        response = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": challenge["pattern"],
        })
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["gaps_expected"], 3)
        self.assertEqual(response.json["gaps_matched"], 3)
        self.assertEqual(response.json["result"], "verified")
        self.assertIsNotNone(response.json["distance_meters"])

    def test_a_partial_match_reports_how_many_landed(self):
        session_id, token = self.start_session(pulse_enabled=True)
        challenge = self.issue_challenge(session_id)
        self.check_in(token)
        # First two gaps on the rhythm, the last one far off it.
        intervals = [challenge["pattern"][0], challenge["pattern"][1],
                     challenge["pattern"][2] + 900]
        response = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": intervals,
        })
        self.assertEqual(response.json["result"], "unverified")
        self.assertEqual(response.json["gaps_expected"], 3)
        self.assertEqual(response.json["gaps_matched"], 2)

    def test_no_camera_intervals_reports_no_gap_count(self):
        session_id, token = self.start_session(pulse_enabled=True)
        self.issue_challenge(session_id)
        self.check_in(token)
        response = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": [], "reason": "camera-unavailable",
        })
        self.assertIsNone(response.json["gaps_matched"])
        self.assertEqual(response.json["gaps_expected"], 3)
        self.assertEqual(response.json["status"], "Pending review")


if __name__ == "__main__":
    unittest.main()

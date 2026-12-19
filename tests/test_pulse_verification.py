import importlib
import json
import os
import unittest
from datetime import date

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db, utcnow
from models import (
    AttendanceRecord, AttendanceSession, Class, Enrollment, PulseChallenge,
    PulseVerification, User,
)

pupscan_app = importlib.import_module("app")

CAMPUS_LOCATION = {"latitude": 14.699749, "longitude": 121.0821838, "accuracy": 5}
FAR_LOCATION = {"latitude": 14.800000, "longitude": 121.2000000, "accuracy": 5}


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


class PulseTestBase(unittest.TestCase):
    def setUp(self):
        app.config.update(
            TESTING=True, WTF_CSRF_ENABLED=False, PUBLIC_BASE_URL="",
            PULSE_CHALLENGE_TTL_SECONDS=180, PULSE_FLASH_MS=350,
            PULSE_TOLERANCE_MS=180, PULSE_MIN_INTERVALS=3, PULSE_MAX_ATTEMPTS=5,
        )
        with app.app_context():
            db.drop_all()
            db.create_all()
            self.instructor = make_user("instructor", "Instructor")
            self.student = make_user("student1", "Student", "2023-0001")
            self.student2 = make_user("student2", "Student", "2023-0002")
            self.class_ = Class(
                code="IT 101", name="Computing", section="BSIT 1-1",
                year_level="1st Year", instructor_id=self.instructor.id,
            )
            db.session.add(self.class_)
            db.session.flush()
            for student in (self.student, self.student2):
                db.session.add(Enrollment(
                    class_id=self.class_.id, user_id=student.id, active=True, status="approved",
                ))
            db.session.commit()
            self.class_id = self.class_.id
            self.student_id = self.student.id
            self.student2_id = self.student2.id
        self.instructor_client = app.test_client()
        login(self.instructor_client, "instructor")

    def start_session(self, pulse_enabled=True):
        created = self.instructor_client.post("/api/sessions", json={
            "class_id": self.class_id,
            "title": "Pulse session",
            "session_date": date.today().isoformat(),
            "late_threshold_minutes": 15,
            "pulse_enabled": pulse_enabled,
        })
        self.assertEqual(created.status_code, 201, created.json)
        session_id = created.json["id"]
        started = self.instructor_client.post(f"/api/sessions/{session_id}/start", json={})
        self.assertEqual(started.status_code, 200, started.json)
        return session_id, started.json["token"]

    def student_client(self, username="student1"):
        client = app.test_client()
        login(client, username)
        return client

    def issue_challenge(self, session_id):
        response = self.instructor_client.post(f"/api/sessions/{session_id}/pulse/start", json={})
        self.assertEqual(response.status_code, 200, response.json)
        return response.json


class ChallengeTests(PulseTestBase):
    def test_challenge_has_a_pattern_and_an_expiry(self):
        session_id, _ = self.start_session()
        challenge = self.issue_challenge(session_id)
        self.assertEqual(len(challenge["pattern"]), 3)
        self.assertTrue(all(500 <= gap <= 4000 for gap in challenge["pattern"]))
        self.assertEqual(challenge["flash_ms"], 350)
        self.assertEqual(challenge["tolerance_ms"], 180)
        self.assertIn("expires_at", challenge)

    def test_each_challenge_gets_a_fresh_pattern(self):
        session_id, _ = self.start_session()
        patterns = {tuple(self.issue_challenge(session_id)["pattern"]) for _ in range(6)}
        self.assertGreater(len(patterns), 1)

    def test_new_challenge_deactivates_the_previous_one(self):
        session_id, _ = self.start_session()
        self.issue_challenge(session_id)
        self.issue_challenge(session_id)
        with app.app_context():
            active = PulseChallenge.query.filter_by(session_id=session_id, active=True).all()
            self.assertEqual(len(active), 1)

    def test_session_without_pulse_cannot_issue_a_challenge(self):
        session_id, _ = self.start_session(pulse_enabled=False)
        response = self.instructor_client.post(f"/api/sessions/{session_id}/pulse/start", json={})
        self.assertEqual(response.status_code, 409)

    def test_pattern_is_never_in_the_session_payload(self):
        session_id, _ = self.start_session()
        self.issue_challenge(session_id)
        instructor_payload = self.instructor_client.get("/api/sessions").json
        student_payload = self.student_client().get("/api/sessions").json
        for payload in (instructor_payload, student_payload):
            dumped = json.dumps(payload)
            self.assertNotIn("pattern", dumped)
            self.assertNotIn("flash_ms", dumped)

    def test_session_payload_reports_pulse_state(self):
        session_id, _ = self.start_session()
        self.issue_challenge(session_id)
        payload = self.instructor_client.get("/api/sessions").json[0]
        self.assertTrue(payload["pulse"]["enabled"])
        self.assertTrue(payload["pulse"]["challenge_active"])


class PulseReportTests(PulseTestBase):
    def check_in(self, token, client=None, location=CAMPUS_LOCATION):
        client = client or self.student_client()
        body = {"token": token}
        if location is not None:
            body["location"] = location
        response = client.post("/api/attendance/scan", json=body)
        self.assertEqual(response.status_code, 200, response.json)
        return response.json

    def test_check_in_on_a_pulse_session_waits_for_confirmation(self):
        session_id, token = self.start_session()
        self.issue_challenge(session_id)
        result = self.check_in(token)
        self.assertEqual(result["status"], "Pending review")
        self.assertTrue(result["pulse_required"])
        with app.app_context():
            record = AttendanceRecord.query.one()
            self.assertEqual(record.pulse.result, "awaiting")

    def test_matching_report_verifies_and_marks_present(self):
        session_id, token = self.start_session()
        challenge = self.issue_challenge(session_id)
        self.check_in(token)
        response = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": challenge["pattern"], "confidence": 0.9,
        })
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["result"], "verified")
        self.assertEqual(response.json["status"], "Present")
        with app.app_context():
            self.assertEqual(AttendanceRecord.query.one().status, "Present")
            self.assertEqual(PulseVerification.query.one().result, "verified")

    def test_report_inside_tolerance_still_verifies(self):
        session_id, token = self.start_session()
        challenge = self.issue_challenge(session_id)
        self.check_in(token)
        noisy = [gap + 120 for gap in challenge["pattern"]]
        response = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": noisy,
        })
        self.assertEqual(response.json["result"], "verified")

    def test_report_outside_tolerance_goes_to_review(self):
        session_id, token = self.start_session()
        challenge = self.issue_challenge(session_id)
        self.check_in(token)
        wrong = [gap + 700 for gap in challenge["pattern"]]
        response = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": wrong,
        })
        self.assertEqual(response.json["result"], "unverified")
        self.assertEqual(response.json["reason"], "pattern-mismatch")
        self.assertEqual(response.json["status"], "Pending review")

    def test_too_few_flashes_goes_to_review(self):
        session_id, token = self.start_session()
        self.issue_challenge(session_id)
        self.check_in(token)
        response = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": [900, 900], "reason": "camera-too-dark",
        })
        self.assertEqual(response.json["result"], "unverified")
        self.assertEqual(response.json["reason"], "camera-too-dark")

    def test_expired_challenge_goes_to_review(self):
        session_id, token = self.start_session()
        challenge = self.issue_challenge(session_id)
        self.check_in(token)
        with app.app_context():
            row = PulseChallenge.query.one()
            row.expires_at = utcnow().replace(year=2000)
            db.session.commit()
        response = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": challenge["pattern"],
        })
        self.assertEqual(response.json["result"], "unverified")
        self.assertEqual(response.json["reason"], "no-active-challenge")

    def test_verified_pulse_without_location_still_needs_review(self):
        session_id, token = self.start_session()
        challenge = self.issue_challenge(session_id)
        self.check_in(token, location=FAR_LOCATION)
        response = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": challenge["pattern"],
        })
        self.assertEqual(response.json["result"], "verified")
        self.assertEqual(response.json["status"], "Pending review")

    def test_repeated_failed_attempts_are_capped(self):
        session_id, token = self.start_session()
        challenge = self.issue_challenge(session_id)
        self.check_in(token)
        client = self.student_client()
        wrong = [gap + 900 for gap in challenge["pattern"]]
        codes = []
        for _ in range(app.config["PULSE_MAX_ATTEMPTS"] + 1):
            response = client.post("/api/attendance/pulse", json={
                "token": token, "intervals": wrong,
            })
            codes.append(response.status_code)
        self.assertEqual(codes[-1], 429)
        self.assertTrue(all(code == 200 for code in codes[:-1]), codes)

    def test_report_before_check_in_is_refused(self):
        session_id, token = self.start_session()
        self.issue_challenge(session_id)
        response = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": [900, 900, 900, 900],
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["reason"], "not_checked_in")

    def test_report_on_a_session_without_pulse_is_refused(self):
        session_id, token = self.start_session(pulse_enabled=False)
        self.check_in(token)
        response = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": [900, 900, 900, 900],
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["reason"], "pulse_not_enabled")

    def test_one_students_report_does_not_verify_another(self):
        session_id, token = self.start_session()
        challenge = self.issue_challenge(session_id)
        self.check_in(token)
        other = self.student_client("student2")
        self.check_in(token, client=other)
        first = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": challenge["pattern"],
        })
        self.assertEqual(first.json["result"], "verified")
        with app.app_context():
            records = {record.student_id: record for record in AttendanceRecord.query.all()}
            self.assertEqual(len(records), 2)
            second = records[self.student2_id]
            self.assertEqual(second.pulse.result, "awaiting")
            self.assertEqual(second.status, "Pending review")

    def test_session_without_pulse_still_records_present(self):
        session_id, token = self.start_session(pulse_enabled=False)
        result = self.check_in(token)
        self.assertEqual(result["status"], "Present")
        self.assertFalse(result["pulse_required"])

    def test_a_longer_report_burns_the_rhythm_without_verifying(self):
        session_id, token = self.start_session()
        challenge = self.issue_challenge(session_id)
        self.check_in(token)
        packed = []
        for offset in (0, 200, 400):
            packed.extend([gap + offset for gap in challenge["pattern"]])
        response = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": packed,
        })
        self.assertEqual(response.json["result"], "unverified")
        self.assertEqual(response.json["reason"], "wrong-interval-count")
        with app.app_context():
            self.assertFalse(PulseChallenge.query.filter_by(active=True).first())

    def test_a_wrong_guess_consumes_the_rhythm(self):
        session_id, token = self.start_session()
        challenge = self.issue_challenge(session_id)
        self.check_in(token)
        wrong = [gap + 400 for gap in challenge["pattern"]]
        first = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": wrong,
        })
        self.assertEqual(first.json["result"], "unverified")
        second = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": challenge["pattern"],
        })
        self.assertEqual(second.json["result"], "unverified")
        self.assertEqual(second.json["reason"], "no-active-challenge")

    def test_an_empty_camera_report_does_not_consume_the_rhythm(self):
        session_id, token = self.start_session()
        challenge = self.issue_challenge(session_id)
        self.check_in(token)
        first = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": [], "reason": "camera-too-dark",
        })
        self.assertEqual(first.json["result"], "unverified")
        with app.app_context():
            self.assertTrue(PulseChallenge.query.filter_by(active=True).first())
        second = self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": challenge["pattern"],
        })
        self.assertEqual(second.json["result"], "verified")

    def test_status_payload_carries_nothing_derived_from_the_rhythm(self):
        session_id, token = self.start_session()
        self.issue_challenge(session_id)
        payload = self.student_client().get(f"/api/attendance/check-in?token={token}").json
        dumped = json.dumps(payload)
        self.assertNotIn("rhythm_ms", dumped)
        self.assertNotIn("pattern", dumped)
        self.assertNotIn("challenge_issued_at", dumped)
        self.assertTrue(payload["pulse"]["challenge_active"])

    def test_instructor_payload_shows_the_pulse_result(self):
        session_id, token = self.start_session()
        challenge = self.issue_challenge(session_id)
        self.check_in(token)
        self.student_client().post("/api/attendance/pulse", json={
            "token": token, "intervals": challenge["pattern"],
        })
        payload = self.instructor_client.get("/api/sessions").json[0]
        self.assertEqual(payload["records"][0]["pulse"]["result"], "verified")


class PulseMatchUnitTests(unittest.TestCase):
    def test_exact_rhythm_matches(self):
        self.assertTrue(pupscan_app.pulse_intervals_match(
            [900, 1800, 900], [900, 1800, 900], 90))

    def test_tolerance_boundary_is_inclusive(self):
        self.assertTrue(pupscan_app.pulse_intervals_match(
            [1000, 1000, 1800], [900, 1000, 1800], 100))
        self.assertFalse(pupscan_app.pulse_intervals_match(
            [1000, 1000, 1800], [900, 1000, 1800], 99))

    def test_order_matters(self):
        self.assertFalse(pupscan_app.pulse_intervals_match(
            [1800, 900, 900], [900, 1800, 900], 90))

    def test_a_longer_report_is_not_searched_for_a_pattern(self):
        self.assertFalse(pupscan_app.pulse_intervals_match(
            [700, 900, 1800, 900], [900, 1800, 900], 90))

    def test_missing_intervals_do_not_match(self):
        self.assertFalse(pupscan_app.pulse_intervals_match(
            [900, 900], [900, 1800, 900], 90))


if __name__ == "__main__":
    unittest.main()

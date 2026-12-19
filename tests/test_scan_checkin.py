import importlib
import os
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db, utcnow
from models import (
    AttendanceRecord, AttendanceSession, Class, Enrollment, User,
)

pupscan_app = importlib.import_module("app")

CAMPUS_LOCATION = {"latitude": 14.699749, "longitude": 121.0821838, "accuracy": 5}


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


class CheckInTestBase(unittest.TestCase):
    def setUp(self):
        app.config.update(
            TESTING=True,
            WTF_CSRF_ENABLED=False,
            QR_ROTATION_SECONDS=20,
            QR_ACCEPTED_WINDOWS=2,
            PUBLIC_BASE_URL="",
        )
        pupscan_app._QR_IMAGE_CACHE.clear()
        with app.app_context():
            db.drop_all()
            db.create_all()
            self.instructor = make_user("instructor", "Instructor")
            self.student = make_user("student1", "Student", "2023-0001")
            self.student2 = make_user("student2", "Student", "2023-0002")
            self.student3 = make_user("student3", "Student", "2023-0003")
            self.outsider = make_user("outsider", "Student", "2023-0009")
            self.class_ = Class(
                code="IT 101", name="Computing", section="BSIT 1-1",
                year_level="1st Year", instructor_id=self.instructor.id,
            )
            db.session.add(self.class_)
            db.session.flush()
            for student in (self.student, self.student2, self.student3):
                db.session.add(Enrollment(
                    class_id=self.class_.id, user_id=student.id, active=True, status="approved",
                ))
            db.session.commit()
            self.class_id = self.class_.id
            self.instructor_id = self.instructor.id
            self.student_id = self.student.id
            self.student2_id = self.student2.id
            self.student3_id = self.student3.id
            self.outsider_id = self.outsider.id
        self.instructor_client = app.test_client()
        login(self.instructor_client, "instructor")

    def start_session(self, title="Attendance", pulse_enabled=False):
        created = self.instructor_client.post("/api/sessions", json={
            "class_id": self.class_id,
            "title": title,
            "session_date": date.today().isoformat(),
            "late_threshold_minutes": 15,
            "pulse_enabled": pulse_enabled,
        })
        self.assertEqual(created.status_code, 201, created.json)
        session_id = created.json["id"]
        started = self.instructor_client.post(f"/api/sessions/{session_id}/start", json={})
        self.assertEqual(started.status_code, 200, started.json)
        return session_id, started.json

    def student_client(self, username):
        client = app.test_client()
        login(client, username)
        return client


FIXED_NOW = datetime(2026, 1, 1, 12, 0, 0)
FIXED_WINDOW = int(FIXED_NOW.timestamp() // 20)


def frozen():
    return mock.patch.object(pupscan_app, "utcnow", return_value=FIXED_NOW)


class RotationTests(CheckInTestBase):
    """The code is derived from a time window, so these tests pin the clock."""

    def test_the_started_session_reports_the_live_window_and_a_countdown(self):
        with frozen():
            session_id, payload = self.start_session()
        self.assertEqual(payload["rotation_seconds"], 20)
        self.assertEqual(payload["window"], FIXED_WINDOW)
        self.assertEqual(payload["seconds_left"], 20)
        self.assertEqual(payload["token"], pupscan_app.qr_token_for(session_id, FIXED_WINDOW))
        self.assertTrue(payload["qr"].startswith("data:image/png;base64,"))

    def test_the_code_changes_with_every_window(self):
        session_id, _ = self.start_session()
        tokens = {pupscan_app.qr_token_for(session_id, FIXED_WINDOW + offset) for offset in range(4)}
        self.assertEqual(len(tokens), 4)

    def test_the_previous_window_is_still_accepted(self):
        with frozen():
            session_id, _ = self.start_session()
            client = self.student_client("student1")
            response = client.post("/api/attendance/scan", json={
                "token": pupscan_app.qr_token_for(session_id, FIXED_WINDOW - 1),
                "location": CAMPUS_LOCATION,
            })
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["status"], "Present")

    def test_a_code_from_two_windows_back_is_reported_as_changed(self):
        with frozen():
            session_id, _ = self.start_session()
            client = self.student_client("student1")
            response = client.post("/api/attendance/scan", json={
                "token": pupscan_app.qr_token_for(session_id, FIXED_WINDOW - 2),
                "location": CAMPUS_LOCATION,
            })
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.json["reason"], "code_rotated")

    def test_a_pulse_session_accepts_one_more_window_of_grace(self):
        with frozen():
            session_id, _ = self.start_session(pulse_enabled=True)
            client = self.student_client("student1")
            inside = client.post("/api/attendance/scan", json={
                "token": pupscan_app.qr_token_for(session_id, FIXED_WINDOW - 2),
                "location": CAMPUS_LOCATION,
            })
            beyond = self.student_client("student2").post("/api/attendance/scan", json={
                "token": pupscan_app.qr_token_for(session_id, FIXED_WINDOW - 3),
                "location": CAMPUS_LOCATION,
            })
        self.assertEqual(inside.status_code, 200, inside.json)
        self.assertEqual(beyond.status_code, 410)
        self.assertEqual(beyond.json["reason"], "code_rotated")

    def test_a_scan_started_at_the_very_start_of_a_pulse_watch_still_lands(self):
        """The whole 30 second camera watch, started on the first second of a window."""
        with frozen():
            session_id, _ = self.start_session(pulse_enabled=True)
            client = self.student_client("student1")
            scan_token = pupscan_app.qr_token_for(session_id, FIXED_WINDOW)
        watch_finished = FIXED_NOW + timedelta(seconds=30)
        with mock.patch.object(pupscan_app, "utcnow", return_value=watch_finished):
            response = client.post("/api/attendance/scan", json={
                "token": scan_token, "location": CAMPUS_LOCATION,
            })
        self.assertEqual(response.status_code, 200, response.json)

    def test_a_ticket_carries_a_slow_phone_past_the_rotation(self):
        with frozen():
            session_id, payload = self.start_session()
            client = self.student_client("student1")
            status = client.get(f"/api/attendance/check-in?token={payload['token']}")
            ticket = status.json["ticket"]
        self.assertTrue(ticket)
        later = FIXED_NOW + timedelta(seconds=120)
        with mock.patch.object(pupscan_app, "utcnow", return_value=later):
            response = client.post("/api/attendance/scan", json={
                "ticket": ticket, "location": CAMPUS_LOCATION,
            })
        self.assertEqual(response.status_code, 200, response.json)

    def test_a_ticket_cannot_be_borrowed_by_another_student(self):
        with frozen():
            _, payload = self.start_session()
            owner = self.student_client("student1")
            ticket = owner.get(f"/api/attendance/check-in?token={payload['token']}").json["ticket"]
            thief = self.student_client("student2")
            response = thief.post("/api/attendance/scan", json={
                "ticket": ticket, "location": CAMPUS_LOCATION,
            })
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.json["reason"], "token_invalid")

    def test_an_expired_ticket_is_refused(self):
        with frozen():
            session_id, _ = self.start_session()
            client = self.student_client("student1")
            stale_ts = int((FIXED_NOW - timedelta(seconds=5)).timestamp())
            stale = f"{session_id}.{stale_ts}.{pupscan_app.checkin_ticket_mac(session_id, self.student_id, stale_ts)}"
            response = client.post("/api/attendance/scan", json={
                "ticket": stale, "location": CAMPUS_LOCATION,
            })
        self.assertEqual(response.status_code, 410)

    def test_the_check_in_page_reports_a_rotated_code(self):
        with frozen():
            session_id, _ = self.start_session()
            client = self.student_client("student1")
            response = client.get(
                f"/api/attendance/check-in?token={pupscan_app.qr_token_for(session_id, FIXED_WINDOW - 2)}"
            )
        self.assertEqual(response.json["state"], "code_rotated")

    def test_the_live_code_endpoint_reports_the_current_window(self):
        with frozen():
            session_id, _ = self.start_session()
            response = self.instructor_client.get(f"/api/sessions/{session_id}/qr")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["token"], pupscan_app.qr_token_for(session_id, FIXED_WINDOW))
        self.assertEqual(response.json["seconds_left"], 20)

    def test_an_ended_session_reports_no_live_code(self):
        session_id, _ = self.start_session()
        self.instructor_client.post(f"/api/sessions/{session_id}/end", json={})
        response = self.instructor_client.get(f"/api/sessions/{session_id}/qr")
        self.assertEqual(response.status_code, 409)


class CheckInStatusTests(CheckInTestBase):
    def test_open_code_reports_the_session(self):
        _, payload = self.start_session(title="Morning class")
        client = self.student_client("student1")
        response = client.get(f"/api/attendance/check-in?token={payload['token']}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["state"], "open")
        self.assertEqual(response.json["session"]["title"], "Morning class")
        self.assertEqual(response.json["session"]["class"], "Computing")

    def test_unknown_token_is_reported_as_invalid(self):
        client = self.student_client("student1")
        response = client.get("/api/attendance/check-in?token=not-a-real-token")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["state"], "token_invalid")

    def test_unenrolled_student_sees_not_enrolled(self):
        _, payload = self.start_session()
        client = self.student_client("outsider")
        response = client.get(f"/api/attendance/check-in?token={payload['token']}")
        self.assertEqual(response.json["state"], "not_enrolled")
        self.assertNotIn("session", response.json)

    def test_ended_session_is_reported(self):
        session_id, payload = self.start_session()
        self.instructor_client.post(f"/api/sessions/{session_id}/end", json={})
        client = self.student_client("student1")
        response = client.get(f"/api/attendance/check-in?token={payload['token']}")
        self.assertEqual(response.json["state"], "session_ended")

    def test_already_checked_in_is_reported_with_status(self):
        _, payload = self.start_session()
        client = self.student_client("student1")
        client.post("/api/attendance/scan", json={
            "token": payload["token"], "location": CAMPUS_LOCATION,
        })
        response = client.get(f"/api/attendance/check-in?token={payload['token']}")
        self.assertEqual(response.json["state"], "already_recorded")
        self.assertEqual(response.json["record_status"], "Present")

    def test_second_check_in_is_refused(self):
        _, payload = self.start_session()
        client = self.student_client("student1")
        first = client.post("/api/attendance/scan", json={
            "token": payload["token"], "location": CAMPUS_LOCATION,
        })
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json["status"], "Present")
        second = client.post("/api/attendance/scan", json={
            "token": payload["token"], "location": CAMPUS_LOCATION,
        })
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json["reason"], "already_recorded")

    def test_missing_location_goes_to_review(self):
        _, payload = self.start_session()
        client = self.student_client("student1")
        response = client.post("/api/attendance/scan", json={"token": payload["token"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["status"], "Pending review")
        self.assertEqual(response.json["location_result"], "unavailable")


class AbsentOnCloseTests(CheckInTestBase):
    def test_closing_a_session_marks_unrecorded_students_absent(self):
        session_id, payload = self.start_session()
        client = self.student_client("student1")
        client.post("/api/attendance/scan", json={
            "token": payload["token"], "location": CAMPUS_LOCATION,
        })
        pending_client = self.student_client("student2")
        pending_client.post("/api/attendance/scan", json={"token": payload["token"]})

        ended = self.instructor_client.post(f"/api/sessions/{session_id}/end", json={})
        self.assertEqual(ended.status_code, 200)
        self.assertEqual(ended.json["absent_recorded"], 1)

        with app.app_context():
            records = {
                record.student_id: record
                for record in AttendanceRecord.query.filter_by(session_id=session_id).all()
            }
            self.assertEqual(records[self.student_id].status, "Present")
            self.assertEqual(records[self.student2_id].status, "Pending review")
            self.assertEqual(records[self.student3_id].status, "Absent")
            self.assertEqual(records[self.student3_id].source, "session_close")

    def test_closing_twice_does_not_duplicate_records(self):
        session_id, _ = self.start_session()
        self.instructor_client.post(f"/api/sessions/{session_id}/end", json={})
        again = self.instructor_client.post(f"/api/sessions/{session_id}/end", json={})
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json["absent_recorded"], 0)
        with app.app_context():
            self.assertEqual(
                AttendanceRecord.query.filter_by(session_id=session_id).count(), 3,
            )

    def test_inactive_enrollment_is_not_marked_absent(self):
        session_id, _ = self.start_session()
        with app.app_context():
            enrollment = Enrollment.query.filter_by(
                class_id=self.class_id, user_id=self.student3_id,
            ).one()
            enrollment.active = False
            db.session.commit()
        ended = self.instructor_client.post(f"/api/sessions/{session_id}/end", json={})
        self.assertEqual(ended.json["absent_recorded"], 2)


class ManualRecordTests(CheckInTestBase):
    def test_instructor_records_attendance_for_a_student(self):
        session_id, _ = self.start_session()
        response = self.instructor_client.post(
            f"/api/sessions/{session_id}/attendance", json={"user_id": self.student_id},
        )
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual(response.json["record"]["status"], "Present")
        with app.app_context():
            record = AttendanceRecord.query.filter_by(session_id=session_id).one()
            self.assertEqual(record.source, "manual")
            self.assertIsNone(record.location_check)

    def test_manual_record_accepts_a_student_id_string(self):
        session_id, _ = self.start_session()
        response = self.instructor_client.post(
            f"/api/sessions/{session_id}/attendance", json={"student_id": "2023-0002"},
        )
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual(response.json["record"]["student_id"], "2023-0002")

    def test_manual_record_rejects_a_duplicate(self):
        session_id, _ = self.start_session()
        self.instructor_client.post(
            f"/api/sessions/{session_id}/attendance", json={"user_id": self.student_id},
        )
        again = self.instructor_client.post(
            f"/api/sessions/{session_id}/attendance", json={"user_id": self.student_id},
        )
        self.assertEqual(again.status_code, 409)

    def test_manual_record_rejects_an_unenrolled_student(self):
        session_id, _ = self.start_session()
        response = self.instructor_client.post(
            f"/api/sessions/{session_id}/attendance", json={"user_id": self.outsider_id},
        )
        self.assertEqual(response.status_code, 403)

    def test_manual_record_requires_an_active_session(self):
        created = self.instructor_client.post("/api/sessions", json={
            "class_id": self.class_id,
            "title": "Draft session",
            "session_date": date.today().isoformat(),
            "late_threshold_minutes": 15,
        })
        session_id = created.json["id"]
        response = self.instructor_client.post(
            f"/api/sessions/{session_id}/attendance", json={"user_id": self.student_id},
        )
        self.assertEqual(response.status_code, 409)

    def test_manual_record_is_limited_to_the_session_instructor(self):
        session_id, _ = self.start_session()
        with app.app_context():
            other = make_user("otherinstructor", "Instructor")
            db.session.commit()
        other_client = app.test_client()
        login(other_client, "otherinstructor")
        response = other_client.post(
            f"/api/sessions/{session_id}/attendance", json={"user_id": self.student_id},
        )
        self.assertEqual(response.status_code, 403)

    def test_students_cannot_record_attendance_for_others(self):
        session_id, _ = self.start_session()
        client = self.student_client("student1")
        response = client.post(
            f"/api/sessions/{session_id}/attendance", json={"user_id": self.student2_id},
        )
        self.assertEqual(response.status_code, 403)


class PublicBaseUrlTests(CheckInTestBase):
    def capture_qr_payload(self, configure):
        captured = []

        def fake_make(data, **kwargs):
            captured.append(data)
            return pupscan_app.Image.new("RGB", (4, 4))

        with mock.patch.object(pupscan_app.qrcode, "make", side_effect=fake_make):
            configure()
        self.assertEqual(len(captured), 1)
        return captured[0]

    def test_configured_public_url_is_used_in_the_code(self):
        app.config["PUBLIC_BASE_URL"] = "https://pupscan.onrender.com"
        try:
            payload = self.capture_qr_payload(lambda: self.start_session())
        finally:
            app.config["PUBLIC_BASE_URL"] = ""
        self.assertTrue(
            payload.startswith("https://pupscan.onrender.com/scan.html?token="), payload,
        )

    def test_request_host_is_used_when_no_public_url_is_set(self):
        payload = self.capture_qr_payload(lambda: self.start_session())
        self.assertTrue(payload.startswith("http://localhost/scan.html?token="), payload)


if __name__ == "__main__":
    unittest.main()

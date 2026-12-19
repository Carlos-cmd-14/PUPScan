import os
import unittest
from datetime import date, datetime, timedelta, timezone

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import AttendanceRecord, AttendanceSession, Class, Enrollment, User


def minutes_ago(minutes):
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=minutes)


class AutoCloseTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            instructor = User(username="instructor", role="Instructor", name="Instructor")
            instructor.set_password("password1")
            student = User(username="student1", role="Student", name="Student One")
            student.set_password("password1")
            db.session.add_all([instructor, student])
            db.session.flush()
            course = Class(code="IT 101", name="Computing", section="BSIT 1-1",
                           instructor_id=instructor.id)
            db.session.add(course)
            db.session.flush()
            db.session.add(Enrollment(class_id=course.id, user_id=student.id, active=True))
            overdue = AttendanceSession(class_id=course.id, instructor_id=instructor.id,
                                        title="Ran long", session_date=date.today(),
                                        start_time=minutes_ago(90), duration_minutes=60,
                                        late_threshold_minutes=15, status="active")
            running = AttendanceSession(class_id=course.id, instructor_id=instructor.id,
                                        title="Still fine", session_date=date.today(),
                                        start_time=minutes_ago(20), duration_minutes=60,
                                        late_threshold_minutes=15, status="active")
            db.session.add_all([overdue, running])
            db.session.commit()
            self.overdue_id = overdue.id
            self.running_id = running.id
        self.client = self.login("instructor")

    def login(self, username):
        client = app.test_client()
        assert client.post("/api/login", json={"username": username, "password": "password1"}).status_code == 200
        assert client.post("/api/legal-consent", json={"agree_to_policy": True}).status_code == 200
        return client

    def test_a_session_past_its_length_closes_itself_and_marks_absentees(self):
        response = self.client.get("/api/sessions/summary")

        self.assertEqual(response.status_code, 200)
        summaries = response.json
        self.assertEqual([s["session_id"] for s in summaries], [self.overdue_id])
        self.assertEqual(summaries[0]["absent"], 1)
        with app.app_context():
            session = db.session.get(AttendanceSession, self.overdue_id)
            self.assertEqual(session.status, "ended")
            self.assertIsNotNone(session.end_time)
            record = AttendanceRecord.query.filter_by(session_id=self.overdue_id).one()
            self.assertEqual(record.status, "Absent")
            self.assertEqual(record.source, "session_close")

    def test_a_session_inside_its_time_is_left_running(self):
        self.client.get("/api/sessions/summary")

        with app.app_context():
            self.assertEqual(db.session.get(AttendanceSession, self.running_id).status, "active")

    def test_the_summary_is_only_reported_once(self):
        first = self.client.get("/api/sessions/summary").json
        second = self.client.get("/api/sessions/summary").json

        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])

    def test_reopening_restores_the_session_and_clears_the_automatic_absences(self):
        self.client.get("/api/sessions/summary")

        reopened = self.client.post(f"/api/sessions/{self.overdue_id}/reopen", json={})

        self.assertEqual(reopened.status_code, 200)
        self.assertEqual(reopened.json["cleared_absences"], 1)
        with app.app_context():
            session = db.session.get(AttendanceSession, self.overdue_id)
            self.assertEqual(session.status, "active")
            self.assertIsNone(session.end_time)
            self.assertEqual(AttendanceRecord.query.filter_by(session_id=self.overdue_id).count(), 0)

    def test_a_running_session_cannot_be_reopened(self):
        response = self.client.post(f"/api/sessions/{self.running_id}/reopen", json={})

        self.assertEqual(response.status_code, 409)


if __name__ == "__main__":
    unittest.main()

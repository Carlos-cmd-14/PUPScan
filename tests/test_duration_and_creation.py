import os
import unittest
from datetime import date, datetime, timedelta, timezone

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import AttendanceRecord, AttendanceSession, Class, Enrollment, User


def minutes_ago(minutes):
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=minutes)


class SessionDurationTests(unittest.TestCase):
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
            course = Class(code="IT 101", name="Lab", section="BSIT 1-1",
                           instructor_id=instructor.id)
            db.session.add(course)
            db.session.flush()
            db.session.add(Enrollment(class_id=course.id, user_id=student.id, active=True))
            db.session.commit()
            self.class_id = course.id
        self.client = self.login("instructor")

    def login(self, username):
        client = app.test_client()
        assert client.post("/api/login", json={"username": username, "password": "password1"}).status_code == 200
        assert client.post("/api/legal-consent", json={"agree_to_policy": True}).status_code == 200
        return client

    def create(self, **extra):
        payload = {"class_id": self.class_id, "title": "Lab",
                   "session_date": date.today().isoformat(), "late_threshold_minutes": 15}
        payload.update(extra)
        response = self.client.post("/api/sessions", json=payload)
        self.assertEqual(response.status_code, 201, response.json)
        return response.json["id"]

    def test_a_three_hour_lab_is_not_closed_after_an_hour(self):
        session_id = self.create(duration_minutes=180)
        with app.app_context():
            session = db.session.get(AttendanceSession, session_id)
            session.status = "active"
            session.start_time = minutes_ago(90)
            db.session.commit()

        self.client.get("/api/sessions/summary")

        with app.app_context():
            session = db.session.get(AttendanceSession, session_id)
            self.assertEqual(session.status, "active")
            self.assertEqual(AttendanceRecord.query.filter_by(session_id=session_id).count(), 0)

    def test_the_same_session_closes_once_its_own_length_passes(self):
        session_id = self.create(duration_minutes=180)
        with app.app_context():
            session = db.session.get(AttendanceSession, session_id)
            session.status = "active"
            session.start_time = minutes_ago(190)
            db.session.commit()

        summaries = self.client.get("/api/sessions/summary").json

        self.assertEqual([s["session_id"] for s in summaries], [session_id])

    def test_length_defaults_to_sixty_when_it_is_not_sent(self):
        session_id = self.create()
        with app.app_context():
            self.assertEqual(db.session.get(AttendanceSession, session_id).duration_minutes, 60)

    def test_an_absurd_length_is_refused(self):
        response = self.client.post("/api/sessions", json={
            "class_id": self.class_id, "title": "Bad",
            "session_date": date.today().isoformat(), "duration_minutes": 5000,
        })
        self.assertEqual(response.status_code, 400)


class SignupNameSplitTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
        self.client = app.test_client()

    def test_a_new_account_is_split_at_creation(self):
        response = self.client.post("/api/signup", json={
            "name": "Juan Dela Cruz", "username": "juandc",
            "email": "juan@example.com", "password": "password1",
            "role": "Student", "student_id": "2026-0001",
            "agree_to_policy": True,
        })
        self.assertEqual(response.status_code, 201, response.json)
        with app.app_context():
            user = User.query.filter_by(username="juandc").one()
            self.assertEqual(user.surname, "Dela Cruz")
            self.assertEqual(user.given_name, "Juan")
            self.assertFalse(user.name_split_uncertain)


if __name__ == "__main__":
    unittest.main()

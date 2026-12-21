import os
import unittest
from datetime import date, datetime

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import AttendanceRecord, AttendanceSession, Class, Enrollment, Feedback, User


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            instructor = self.make_user("instructor", "Instructor")
            student = self.make_user("student", "Student")
            db.session.add_all([instructor, student])
            db.session.flush()
            self.attended_class_id = self.add_class(instructor.id, "Attended")
            self.enrolled_class_id = self.add_class(instructor.id, "Not attended")
            db.session.add_all([
                Enrollment(user_id=student.id, class_id=self.attended_class_id),
                Enrollment(user_id=student.id, class_id=self.enrolled_class_id),
            ])
            session = AttendanceSession(
                class_id=self.attended_class_id,
                instructor_id=instructor.id,
                title="Class attendance",
                session_date=date(2026, 12, 15),
                start_time=datetime(2026, 12, 15),
                status="ended",
            )
            db.session.add(session)
            db.session.flush()
            self.attended_session_id = session.id
            db.session.add(AttendanceRecord(
                session_id=session.id,
                student_id=student.id,
                status="Present",
            ))
            db.session.commit()

        self.client = app.test_client()
        login = self.client.post("/api/login", json={
            "username": "student",
            "password": "password1",
        })
        self.assertEqual(login.status_code, 200)
        consent = self.client.post(
            "/api/legal-consent", json={"agree_to_policy": True}
        )
        self.assertEqual(consent.status_code, 200)

    @staticmethod
    def make_user(username, role):
        user = User(username=username, role=role, name=username.title())
        user.set_password("password1")
        return user

    @staticmethod
    def add_class(instructor_id, name):
        class_ = Class(
            code=name[:4].upper(),
            name=name,
            section="A",
            instructor_id=instructor_id,
        )
        db.session.add(class_)
        db.session.flush()
        return class_.id

    def test_feedback_session_list_includes_only_attended_sessions(self):
        response = self.client.get("/api/feedback/sessions")

        self.assertEqual(response.status_code, 200)
        rows = response.get_json()
        self.assertEqual([row["id"] for row in rows], [self.attended_session_id])
        self.assertEqual(rows[0]["class_id"], self.attended_class_id)

    def test_student_cannot_submit_feedback_for_an_unattended_session(self):
        response = self.client.post("/api/feedback", json={
            "session_id": self.attended_session_id + 1,
            "rating": 5,
        })

        self.assertEqual(response.status_code, 403)
        self.assertIn("attended", response.get_json()["error"])

    def test_student_can_submit_feedback_for_an_attended_session(self):
        response = self.client.post("/api/feedback", json={
            "session_id": self.attended_session_id,
            "rating": 5,
            "comment": "Clear lectures",
        })

        self.assertEqual(response.status_code, 200)
        # The row knows the class and the session, and nothing about the student.
        with app.app_context():
            row = db.session.query(Feedback).one()
            self.assertEqual(row.class_id, self.attended_class_id)
            self.assertEqual(row.session_id, self.attended_session_id)
            self.assertEqual(row.comment, "Clear lectures")
            self.assertTrue(row.submission_key)
            self.assertFalse(hasattr(row, "student_id"))

    def test_one_response_per_student_per_session(self):
        first = self.client.post("/api/feedback", json={
            "session_id": self.attended_session_id, "rating": 5,
        })
        self.assertEqual(first.status_code, 200)
        second = self.client.post("/api/feedback", json={
            "session_id": self.attended_session_id, "rating": 1,
        })
        self.assertEqual(second.status_code, 409)
        self.assertIn("already", second.get_json()["error"])


if __name__ == "__main__":
    unittest.main()

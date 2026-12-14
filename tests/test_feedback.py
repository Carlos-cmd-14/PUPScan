import os
import unittest
from datetime import date, datetime

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import AttendanceRecord, AttendanceSession, Class, Enrollment, User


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

    def test_feedback_class_list_includes_only_attended_classes(self):
        response = self.client.get("/api/feedback/classes")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [class_["id"] for class_ in response.get_json()],
            [self.attended_class_id],
        )

    def test_student_cannot_submit_feedback_for_unattended_class(self):
        response = self.client.post("/api/feedback", json={
            "class_id": self.enrolled_class_id,
            "rating": 5,
        })

        self.assertEqual(response.status_code, 403)
        self.assertIn("attended", response.get_json()["error"])

    def test_student_can_submit_feedback_for_attended_class(self):
        response = self.client.post("/api/feedback", json={
            "class_id": self.attended_class_id,
            "rating": 5,
        })

        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()

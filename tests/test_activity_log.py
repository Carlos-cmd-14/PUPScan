import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import AuditLog, AuditLogScope, Class, User


class ActivityLogAccessTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            self.admin = self.make_user("admin", "Administrator")
            self.instructor = self.make_user("instructor", "Instructor")
            self.other_instructor = self.make_user("other-instructor", "Instructor")
            self.student = self.make_user("student", "Student")
            self.other_student = self.make_user("other-student", "Student")
            db.session.add_all([
                self.admin, self.instructor, self.other_instructor,
                self.student, self.other_student,
            ])
            db.session.flush()
            self.class_one = Class(
                code="A1", name="Class One", section="A",
                instructor_id=self.instructor.id,
            )
            self.class_two = Class(
                code="B1", name="Class Two", section="B",
                instructor_id=self.other_instructor.id,
            )
            db.session.add_all([self.class_one, self.class_two])
            db.session.flush()
            self.add_log(self.student.id, "student_scan", self.class_one.id, self.student.id)
            self.add_log(self.other_student.id, "other_student_scan", self.class_two.id,
                         self.other_student.id)
            self.add_log(self.instructor.id, "instructor_review", self.class_one.id,
                         self.student.id)
            self.add_log(self.admin.id, "admin_action")
            db.session.commit()
        self.client = app.test_client()

    @staticmethod
    def make_user(username, role):
        user = User(username=username, role=role, name=username.title())
        user.set_password("password1")
        return user

    @staticmethod
    def add_log(actor_id, action, class_id=None, subject_user_id=None):
        event = AuditLog(actor_id=actor_id, action=action, details=action)
        db.session.add(event)
        db.session.flush()
        if class_id is not None or subject_user_id is not None:
            db.session.add(AuditLogScope(
                audit_log_id=event.id,
                class_id=class_id,
                subject_user_id=subject_user_id,
            ))

    def login(self, username):
        response = self.client.post(
            "/api/login", json={"username": username, "password": "password1"}
        )
        self.assertEqual(response.status_code, 200)
        consent = self.client.post(
            "/api/legal-consent", json={"agree_to_policy": True}
        )
        self.assertEqual(consent.status_code, 200)

    def test_student_sees_only_personal_and_subject_activity(self):
        self.login("student")
        response = self.client.get("/api/activity")

        self.assertEqual(response.status_code, 200)
        actions = {item["action"] for item in response.json["items"]}
        self.assertEqual(actions, {
            "login", "legal_policy_accepted", "student_scan", "instructor_review",
        })

    def test_instructor_sees_only_events_for_assigned_classes(self):
        self.login("instructor")
        response = self.client.get("/api/activity")

        self.assertEqual(response.status_code, 200)
        actions = {item["action"] for item in response.json["items"]}
        self.assertEqual(actions, {
            "login", "legal_policy_accepted", "student_scan", "instructor_review",
        })

    def test_administrator_sees_all_events(self):
        self.login("admin")
        response = self.client.get("/api/activity")

        self.assertEqual(response.status_code, 200)
        actions = {item["action"] for item in response.json["items"]}
        self.assertEqual(actions, {
            "login", "legal_policy_accepted", "student_scan", "other_student_scan",
            "instructor_review", "admin_action",
        })


if __name__ == "__main__":
    unittest.main()

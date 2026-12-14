import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import Class, Enrollment, User


class EnrollmentValidationTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            self.admin = self.make_user("admin", "Administrator")
            self.instructor = self.make_user("instructor", "Instructor")
            self.other_instructor = self.make_user("other-instructor", "Instructor")
            self.student = self.make_user(
                "student", "Student", student_id="2024-00124"
            )
            db.session.add_all([
                self.admin, self.instructor, self.other_instructor, self.student,
            ])
            db.session.flush()
            self.class_ = Class(
                code="A1", name="Class One", section="A",
                instructor_id=self.instructor.id,
            )
            db.session.add(self.class_)
            db.session.commit()
            self.student_user_id = self.student.id
            self.class_id = self.class_.id
        self.client = app.test_client()

    @staticmethod
    def make_user(username, role, student_id=None):
        user = User(
            username=username, role=role, name=username.title(),
            student_id=student_id,
        )
        user.set_password("password1")
        return user

    def login(self, username):
        response = self.client.post(
            "/api/login", json={"username": username, "password": "password1"}
        )
        self.assertEqual(response.status_code, 200)
        consent = self.client.post(
            "/api/legal-consent", json={"agree_to_policy": True}
        )
        self.assertEqual(consent.status_code, 200)

    def enroll_as_admin(self, student_id):
        return self.client.post(
            f"/api/classes/{self.class_id}/enroll",
            json={"student_id": student_id},
        )

    def test_admin_enrollment_uses_student_id(self):
        self.login("admin")

        response = self.enroll_as_admin("2024-00124")

        self.assertEqual(response.status_code, 200)
        with app.app_context():
            enrollment = Enrollment.query.one()
            self.assertEqual(enrollment.user.student_id, "2024-00124")
            self.assertTrue(enrollment.active)
            self.assertEqual(enrollment.status, "approved")

    def test_admin_enrollment_rejects_missing_or_unknown_student_id(self):
        self.login("admin")

        for student_id, expected_status in (("", 400), ("not-found", 404)):
            with self.subTest(student_id=student_id):
                response = self.enroll_as_admin(student_id)
                self.assertEqual(response.status_code, expected_status)

    def test_admin_enrollment_rejects_inactive_student(self):
        self.login("admin")
        with app.app_context():
            student = User.query.filter_by(student_id="2024-00124").one()
            student.active = False
            db.session.commit()

        response = self.enroll_as_admin("2024-00124")

        self.assertEqual(response.status_code, 404)

    def test_admin_enrollment_rejects_duplicate_active_enrollment(self):
        self.login("admin")
        with app.app_context():
            db.session.add(Enrollment(
                user_id=self.student_user_id, class_id=self.class_id, active=True,
            ))
            db.session.commit()

        response = self.enroll_as_admin("2024-00124")

        self.assertEqual(response.status_code, 409)

    def test_student_self_enrollment_rejects_duplicate(self):
        with app.app_context():
            db.session.add(Enrollment(
                user_id=self.student_user_id, class_id=self.class_id, active=True,
            ))
            db.session.commit()
        self.login("student")

        response = self.client.post(f"/api/classes/{self.class_id}/join", json={})

        self.assertEqual(response.status_code, 409)

    def test_student_enrollment_waits_for_instructor_approval(self):
        self.login("student")
        response = self.client.post(f"/api/classes/{self.class_id}/join", json={})

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json["status"], "pending")
        with app.app_context():
            enrollment = Enrollment.query.one()
            enrollment_id = enrollment.id
            self.assertFalse(enrollment.active)
            self.assertEqual(enrollment.status, "pending")

        self.client.post("/api/logout", json={})
        self.login("instructor")
        requests = self.client.get(
            f"/api/classes/{self.class_id}/enrollment-requests"
        )
        self.assertEqual(requests.status_code, 200)
        self.assertEqual(requests.json[0]["student_id"], "2024-00124")

        approval = self.client.put(
            f"/api/classes/{self.class_id}/enrollment-requests/{enrollment_id}",
            json={"decision": "approve"},
        )

        self.assertEqual(approval.status_code, 200)
        with app.app_context():
            enrollment = Enrollment.query.one()
            self.assertTrue(enrollment.active)
            self.assertEqual(enrollment.status, "approved")

    def test_only_assigned_instructor_can_review_requests(self):
        self.login("student")
        self.client.post(f"/api/classes/{self.class_id}/join", json={})
        self.client.post("/api/logout", json={})
        self.login("other-instructor")

        response = self.client.get(
            f"/api/classes/{self.class_id}/enrollment-requests"
        )

        self.assertEqual(response.status_code, 403)

    def test_rejected_request_can_be_submitted_again(self):
        self.login("student")
        self.client.post(f"/api/classes/{self.class_id}/join", json={})
        with app.app_context():
            enrollment_id = Enrollment.query.one().id
        self.client.post("/api/logout", json={})
        self.login("instructor")
        rejection = self.client.put(
            f"/api/classes/{self.class_id}/enrollment-requests/{enrollment_id}",
            json={"decision": "reject"},
        )
        self.assertEqual(rejection.status_code, 200)
        self.client.post("/api/logout", json={})
        self.login("student")

        response = self.client.post(f"/api/classes/{self.class_id}/join", json={})

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json["status"], "pending")


if __name__ == "__main__":
    unittest.main()

import importlib
import os
import unittest
from datetime import date, datetime, timedelta

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db

pupscan_app = importlib.import_module("app")
from models import (
    AttendanceRecord,
    AttendanceSession,
    AuditLog,
    Class,
    Enrollment,
    User,
)


class DeleteAndArchiveTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            self.instructor = self.make_user("instructor", "Instructor")
            self.other_instructor = self.make_user("other", "Instructor")
            self.student = self.make_user("student", "Student", student_id="2026-00001")
            self.idle_student = self.make_user("idle", "Student", student_id="2026-00002")
            self.admin = self.make_user("admin", "Administrator")
            db.session.add_all(
                [self.instructor, self.other_instructor, self.student, self.idle_student, self.admin]
            )
            db.session.flush()
            self.instructor_id = self.instructor.id
            self.student_id = self.student.id
            self.idle_student_id = self.idle_student.id
            self.recorded_class_id = self.add_class(self.instructor.id, "Recorded")
            self.empty_class_id = self.add_class(self.instructor.id, "Empty")
            self.other_class_id = self.add_class(self.other_instructor.id, "Other")
            db.session.add(Enrollment(user_id=self.student.id, class_id=self.recorded_class_id))
            self.recorded_session_id = self.add_record(
                self.recorded_class_id, self.instructor.id, date(2026, 12, 15)
            )
            self.empty_session_id = self.add_session(
                self.empty_class_id, self.instructor.id, date(2026, 12, 16)
            )
            db.session.commit()
        self.client = app.test_client()
        self.login("instructor")

    def login(self, username):
        self.client.post("/api/logout")
        response = self.client.post(
            "/api/login", json={"username": username, "password": "password1"}
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.client.post("/api/legal-consent", json={"agree_to_policy": True})

    @staticmethod
    def make_user(username, role, student_id=None):
        user = User(username=username, role=role, name=username.title(), student_id=student_id)
        user.set_password("password1")
        return user

    @staticmethod
    def add_class(instructor_id, name):
        class_ = Class(code=name[:4].upper(), name=name, section="A", instructor_id=instructor_id)
        db.session.add(class_)
        db.session.flush()
        return class_.id

    @staticmethod
    def add_session(class_id, instructor_id, session_date):
        session = AttendanceSession(
            class_id=class_id,
            instructor_id=instructor_id,
            title="Class attendance",
            session_date=session_date,
            start_time=datetime.combine(session_date, datetime.min.time()),
            status="ended",
        )
        db.session.add(session)
        db.session.flush()
        return session.id

    def add_record(self, class_id, instructor_id, session_date):
        session_id = self.add_session(class_id, instructor_id, session_date)
        db.session.add(
            AttendanceRecord(
                session_id=session_id,
                student_id=self.student_id,
                status="Present",
                recorded_at=datetime.combine(session_date, datetime.min.time()),
            )
        )
        return session_id

    # ---- classes ---------------------------------------------------------
    def test_class_with_attendance_is_archived_and_the_record_survives(self):
        response = self.client.delete(f"/api/classes/{self.recorded_class_id}")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        body = response.get_json()
        self.assertTrue(body["archived"])
        self.assertFalse(body["deleted"])
        with app.app_context():
            class_ = db.session.get(Class, self.recorded_class_id)
            self.assertIsNotNone(class_, "an archived class must still exist")
            self.assertTrue(class_.archived)
            self.assertIsNotNone(class_.archived_at)
            self.assertEqual(
                AttendanceRecord.query.filter_by(session_id=self.recorded_session_id).count(), 1
            )
            entry = AuditLog.query.filter_by(action="class_archived").one()
            self.assertEqual(entry.scope.class_id, self.recorded_class_id)

    def test_class_with_a_session_but_no_records_is_archived(self):
        response = self.client.delete(f"/api/classes/{self.empty_class_id}")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["archived"])
        with app.app_context():
            self.assertIsNotNone(db.session.get(Class, self.empty_class_id))

    def test_class_with_no_sessions_is_deleted_outright(self):
        with app.app_context():
            fresh_id = self.add_class(self.instructor_id, "Fresh")
            db.session.commit()
        response = self.client.delete(f"/api/classes/{fresh_id}")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertTrue(body["deleted"])
        self.assertFalse(body["archived"])
        with app.app_context():
            self.assertIsNone(db.session.get(Class, fresh_id))
            self.assertEqual(AuditLog.query.filter_by(action="class_deleted").count(), 1)

    def test_archived_class_leaves_the_lists(self):
        self.client.delete(f"/api/classes/{self.recorded_class_id}")
        listing = self.client.get("/api/classes")
        self.assertEqual(listing.status_code, 200)
        ids = [c["id"] for c in listing.get_json()]
        self.assertNotIn(self.recorded_class_id, ids)

    def test_archived_class_reaches_the_report_picker_only_when_asked(self):
        self.client.delete(f"/api/classes/{self.recorded_class_id}")
        plain = [c["id"] for c in self.client.get("/api/classes").get_json()]
        self.assertNotIn(self.recorded_class_id, plain)
        wide = self.client.get("/api/classes?include_archived=1").get_json()
        entry = [c for c in wide if c["id"] == self.recorded_class_id]
        self.assertEqual(len(entry), 1)
        self.assertTrue(entry[0]["archived"])

    def test_archived_class_cannot_be_joined_or_started(self):
        self.client.delete(f"/api/classes/{self.recorded_class_id}")
        self.login("idle")
        join = self.client.post(f"/api/classes/{self.recorded_class_id}/join", json={})
        self.assertEqual(join.status_code, 409)
        self.login("instructor")
        start = self.client.post(f"/api/sessions/{self.recorded_session_id}/start", json={})
        self.assertEqual(start.status_code, 409)

    def test_archived_class_records_still_reach_the_report(self):
        self.client.delete(f"/api/classes/{self.recorded_class_id}")
        response = self.client.post(
            "/api/reports/csv", json={"class_id": self.recorded_class_id}
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertIn("Student", response.get_data(as_text=True))

    def test_another_instructors_class_cannot_be_removed(self):
        response = self.client.delete(f"/api/classes/{self.other_class_id}")
        self.assertEqual(response.status_code, 403)
        with app.app_context():
            self.assertFalse(db.session.get(Class, self.other_class_id).archived)

    def test_check_in_is_refused_on_an_archived_class(self):
        with app.app_context():
            class_id = self.add_class(self.instructor_id, "Archived")
            db.session.add(Enrollment(user_id=self.student_id, class_id=class_id, active=True))
            session_id = self.add_session(class_id, self.instructor_id, date(2026, 12, 17))
            session = db.session.get(AttendanceSession, session_id)
            session.status = "active"
            session.start_time = pupscan_app.utcnow()
            session.end_time = pupscan_app.utcnow() + timedelta(hours=2)
            db.session.commit()
        self.client.delete(f"/api/classes/{class_id}")
        self.login("student")
        # The live window, so the token is valid whatever the wall clock says.
        window = pupscan_app.qr_window(pupscan_app.utcnow())
        token = pupscan_app.qr_token_for(session_id, window)
        response = self.client.post("/api/attendance/scan", json={"token": token})
        self.assertEqual(response.status_code, 409, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["reason"], "class_archived")

    # ---- sessions --------------------------------------------------------
    def test_session_with_records_cannot_be_deleted(self):
        response = self.client.delete(f"/api/sessions/{self.recorded_session_id}")
        self.assertEqual(response.status_code, 409)
        self.assertIn("records", response.get_json()["error"])
        with app.app_context():
            self.assertIsNotNone(db.session.get(AttendanceSession, self.recorded_session_id))

    def test_session_without_records_is_deleted(self):
        response = self.client.delete(f"/api/sessions/{self.empty_session_id}")
        self.assertEqual(response.status_code, 200)
        with app.app_context():
            self.assertIsNone(db.session.get(AttendanceSession, self.empty_session_id))
            self.assertEqual(AuditLog.query.filter_by(action="session_deleted").count(), 1)

    # ---- users -----------------------------------------------------------
    def test_user_holding_records_is_deactivated_not_erased(self):
        self.login("admin")
        response = self.client.delete(f"/api/users/{self.student_id}")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertTrue(body["deactivated"])
        self.assertFalse(body["deleted"])
        with app.app_context():
            user = db.session.get(User, self.student_id)
            self.assertIsNotNone(user)
            self.assertFalse(user.active)
            self.assertEqual(
                AttendanceRecord.query.filter_by(student_id=self.student_id).count(), 1
            )
            self.assertEqual(AuditLog.query.filter_by(action="user_deactivated").count(), 1)

    def test_user_without_records_is_deleted(self):
        self.login("admin")
        response = self.client.delete(f"/api/users/{self.idle_student_id}")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["deleted"])
        with app.app_context():
            self.assertIsNone(db.session.get(User, self.idle_student_id))
            self.assertEqual(AuditLog.query.filter_by(action="user_deleted").count(), 1)

    def test_enrolled_user_without_records_is_deactivated(self):
        self.login("admin")
        with app.app_context():
            enrolled = self.make_user("enrolled", "Student", student_id="2026-00003")
            db.session.add(enrolled)
            db.session.flush()
            db.session.add(Enrollment(user_id=enrolled.id, class_id=self.empty_class_id))
            db.session.commit()
            enrolled_id = enrolled.id
        response = self.client.delete(f"/api/users/{enrolled_id}")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["deactivated"])
        with app.app_context():
            self.assertFalse(db.session.get(User, enrolled_id).active)

    def test_you_cannot_remove_your_own_account(self):
        self.login("admin")
        with app.app_context():
            admin_id = User.query.filter_by(username="admin").one().id
        response = self.client.delete(f"/api/users/{admin_id}")
        self.assertEqual(response.status_code, 409)


if __name__ == "__main__":
    unittest.main()

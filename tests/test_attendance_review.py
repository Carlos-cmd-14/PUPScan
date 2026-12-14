import os
import unittest
from datetime import date, datetime, timedelta, timezone

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import (
    AttendanceLocationCheck,
    AttendanceRecord,
    AttendanceSession,
    Class,
    User,
)


class AttendanceReviewTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            self.instructor = self.make_user("instructor", "Instructor")
            other_instructor = self.make_user("other-instructor", "Instructor")
            students = [
                self.make_user("student-one", "Student"),
                self.make_user("student-two", "Student"),
            ]
            db.session.add_all([self.instructor, other_instructor, *students])
            db.session.flush()
            owned_class = Class(
                code="A1", name="Owned Class", section="A",
                instructor_id=self.instructor.id,
            )
            other_class = Class(
                code="B1", name="Other Class", section="B",
                instructor_id=other_instructor.id,
            )
            db.session.add_all([owned_class, other_class])
            db.session.flush()
            started_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=30)
            owned_session = AttendanceSession(
                class_id=owned_class.id,
                instructor_id=self.instructor.id,
                title="Owned session",
                session_date=date.today(),
                start_time=started_at,
                late_threshold_minutes=15,
                status="active",
            )
            other_session = AttendanceSession(
                class_id=other_class.id,
                instructor_id=other_instructor.id,
                title="Other session",
                session_date=date.today(),
                start_time=started_at,
                late_threshold_minutes=15,
                status="active",
            )
            db.session.add_all([owned_session, other_session])
            db.session.flush()
            records = [
                AttendanceRecord(
                    session_id=owned_session.id,
                    student_id=students[0].id,
                    status="Pending review",
                    recorded_at=started_at + timedelta(minutes=5),
                ),
                AttendanceRecord(
                    session_id=owned_session.id,
                    student_id=students[1].id,
                    status="Pending review",
                    recorded_at=started_at + timedelta(minutes=20),
                ),
                AttendanceRecord(
                    session_id=other_session.id,
                    student_id=students[0].id,
                    status="Pending review",
                    recorded_at=started_at + timedelta(minutes=5),
                ),
            ]
            db.session.add_all(records)
            db.session.flush()
            for record in records:
                db.session.add(AttendanceLocationCheck(
                    record_id=record.id,
                    result="uncertain",
                    accuracy_meters=15,
                ))
            db.session.commit()
            self.owned_record_ids = [records[0].id, records[1].id]
            self.foreign_record_id = records[2].id
        self.client = app.test_client()
        login = self.client.post("/api/login", json={
            "username": "instructor", "password": "password1",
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

    def test_batch_allow_updates_only_selected_pending_records(self):
        response = self.client.post("/api/attendance/review-batch", json={
            "record_ids": self.owned_record_ids,
        })

        self.assertEqual(response.status_code, 200)
        statuses = {record["id"]: record["status"] for record in response.json["records"]}
        self.assertEqual(statuses[self.owned_record_ids[0]], "Present")
        self.assertEqual(statuses[self.owned_record_ids[1]], "Late")
        with app.app_context():
            records = [
                db.session.get(AttendanceRecord, record_id)
                for record_id in self.owned_record_ids
            ]
            self.assertTrue(all(record.location_check.instructor_decision == "allow" for record in records))

    def test_batch_allow_rejects_other_instructors_records_atomically(self):
        response = self.client.post("/api/attendance/review-batch", json={
            "record_ids": [self.owned_record_ids[0], self.foreign_record_id],
        })

        self.assertEqual(response.status_code, 403)
        with app.app_context():
            owned = db.session.get(AttendanceRecord, self.owned_record_ids[0])
            foreign = db.session.get(AttendanceRecord, self.foreign_record_id)
            self.assertEqual(owned.status, "Pending review")
            self.assertEqual(foreign.status, "Pending review")

    def test_batch_allow_requires_distinct_record_ids(self):
        response = self.client.post("/api/attendance/review-batch", json={
            "record_ids": [self.owned_record_ids[0], self.owned_record_ids[0]],
        })

        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()

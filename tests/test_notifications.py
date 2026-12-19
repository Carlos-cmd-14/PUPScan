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


def utc_minutes_ago(minutes):
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=minutes)


class NotificationFeedTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            instructor = self.make_user("instructor", "Instructor")
            other = self.make_user("other-instructor", "Instructor")
            students = [
                self.make_user("student-one", "Student"),
                self.make_user("student-two", "Student"),
                self.make_user("student-three", "Student"),
            ]
            db.session.add_all([instructor, other, *students])
            db.session.flush()
            owned_class = Class(code="A1", name="Owned Class", section="A",
                                instructor_id=instructor.id)
            other_class = Class(code="B1", name="Other Class", section="B",
                                instructor_id=other.id)
            db.session.add_all([owned_class, other_class])
            db.session.flush()

            review_session = AttendanceSession(
                class_id=owned_class.id, instructor_id=instructor.id,
                title="Review session", session_date=date.today(),
                start_time=utc_minutes_ago(30), late_threshold_minutes=15,
                status="active",
            )
            overdue_session = AttendanceSession(
                class_id=owned_class.id, instructor_id=instructor.id,
                title="Overdue session", session_date=date.today(),
                start_time=utc_minutes_ago(180), duration_minutes=60,
                late_threshold_minutes=15, status="active",
            )
            ended_session = AttendanceSession(
                class_id=owned_class.id, instructor_id=instructor.id,
                title="Ended session", session_date=date.today(),
                start_time=utc_minutes_ago(240), end_time=utc_minutes_ago(120),
                duration_minutes=60, late_threshold_minutes=15, status="ended",
            )
            foreign_session = AttendanceSession(
                class_id=other_class.id, instructor_id=other.id,
                title="Foreign session", session_date=date.today(),
                start_time=utc_minutes_ago(30), late_threshold_minutes=15,
                status="active",
            )
            db.session.add_all([review_session, overdue_session, ended_session, foreign_session])
            db.session.flush()
            pending = AttendanceRecord(session_id=review_session.id, student_id=students[0].id,
                                       status="Pending review", recorded_at=utc_minutes_ago(20))
            db.session.add(pending)
            db.session.flush()
            db.session.add(AttendanceLocationCheck(record_id=pending.id, result="uncertain",
                                                   accuracy_meters=15))
            db.session.add_all([
                AttendanceRecord(session_id=review_session.id, student_id=students[1].id,
                                 status="Present", recorded_at=utc_minutes_ago(18)),
                AttendanceRecord(session_id=ended_session.id, student_id=students[0].id,
                                 status="Absent", recorded_at=utc_minutes_ago(120)),
                AttendanceRecord(session_id=ended_session.id, student_id=students[2].id,
                                 status="Absent", recorded_at=utc_minutes_ago(120)),
                AttendanceRecord(session_id=foreign_session.id, student_id=students[0].id,
                                 status="Pending review", recorded_at=utc_minutes_ago(20)),
            ])
            db.session.commit()
        self.client = self.login("instructor")

    @staticmethod
    def make_user(username, role):
        user = User(username=username, role=role, name=username.title())
        user.set_password("password1")
        return user

    def login(self, username):
        client = app.test_client()
        response = client.post("/api/login", json={"username": username, "password": "password1"})
        self.assertEqual(response.status_code, 200)
        consent = client.post("/api/legal-consent", json={"agree_to_policy": True})
        self.assertEqual(consent.status_code, 200)
        return client

    def test_feed_derives_only_the_instructors_own_items(self):
        response = self.client.get("/api/notifications")

        self.assertEqual(response.status_code, 200)
        kinds = sorted(item["kind"] for item in response.json["items"])
        self.assertEqual(kinds, ["absent", "review"])
        self.assertEqual(response.json["unread"], 2)
        for item in response.json["items"]:
            self.assertNotIn("Foreign session", item["detail"])

    def test_badge_counts_exactly_the_items_shown(self):
        payload = self.client.get("/api/notifications").json

        self.assertEqual(payload["unread"], len(payload["items"]))
        self.assertTrue(all(item["read"] is False for item in payload["items"]))

    def test_absent_item_carries_the_session_it_belongs_to(self):
        payload = self.client.get("/api/notifications").json
        absent = next(item for item in payload["items"] if item["kind"] == "absent")

        self.assertEqual(absent["title"], "2 students marked absent")
        self.assertIn("Ended session", absent["detail"])
        self.assertTrue(absent["session_id"])
        self.assertTrue(absent["class_id"])
        self.assertTrue(absent["session_date"])

    def test_marking_seen_clears_the_badge_without_hiding_the_item(self):
        payload = self.client.get("/api/notifications").json
        keys = [item["key"] for item in payload["items"]]

        marked = self.client.post("/api/notifications/seen", json={"keys": keys})
        self.assertEqual(marked.status_code, 200)
        self.assertEqual(marked.json["marked"], 2)

        after = self.client.get("/api/notifications").json
        self.assertEqual(after["unread"], 0)
        self.assertEqual(len(after["items"]), 2)
        self.assertTrue(all(item["read"] for item in after["items"]))

    def test_marking_seen_is_idempotent(self):
        keys = [item["key"] for item in self.client.get("/api/notifications").json["items"]]

        self.client.post("/api/notifications/seen", json={"keys": keys})
        again = self.client.post("/api/notifications/seen", json={"keys": keys})

        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json["marked"], 0)

    def test_seen_state_does_not_leak_between_instructors(self):
        keys = [item["key"] for item in self.client.get("/api/notifications").json["items"]]
        self.client.post("/api/notifications/seen", json={"keys": keys})

        other = self.login("other-instructor")
        payload = other.get("/api/notifications").json

        self.assertEqual(payload["unread"], len(payload["items"]))
        self.assertTrue(all(item["read"] is False for item in payload["items"]))

    def test_a_reviewed_record_drops_out_of_the_feed(self):
        payload = self.client.get("/api/notifications").json
        review = next(item for item in payload["items"] if item["kind"] == "review")

        reviewed = self.client.post(
            f"/api/attendance/{review['record_id']}/review", json={"decision": "allow"}
        )
        self.assertEqual(reviewed.status_code, 200)

        after = self.client.get("/api/notifications").json
        self.assertNotIn(review["key"], [item["key"] for item in after["items"]])

    def test_students_and_administrators_do_not_get_the_feed(self):
        student = self.login("student-one")
        self.assertEqual(student.get("/api/notifications").status_code, 403)
        self.assertEqual(
            student.post("/api/notifications/seen", json={"keys": ["review:record:1"]}).status_code,
            403,
        )

    def test_seen_endpoint_rejects_a_malformed_payload(self):
        response = self.client.post("/api/notifications/seen", json={"keys": "review:record:1"})

        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()

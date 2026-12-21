import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import Class, Feedback, User


class FeedbackReadTests(unittest.TestCase):
    """The read side of feedback: what an instructor and an administrator see."""

    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            owner = self.make_user("owner", "Instructor")
            other = self.make_user("other", "Instructor")
            spare = self.make_user("spare", "Instructor")
            admin = self.make_user("admin", "Administrator")
            student = self.make_user("student", "Student")
            student_two = self.make_user("student2", "Student")
            db.session.add_all([owner, other, spare, admin, student, student_two])
            db.session.flush()
            self.owner_id = owner.id
            self.other_id = other.id
            self.spare_id = spare.id
            self.student_id = student.id
            self.student_two_id = student_two.id
            self.owner_class = self.add_class(owner.id, "Owned")
            self.empty_class = self.add_class(owner.id, "Empty")
            self.other_class = self.add_class(other.id, "Other")
            # A response carries no student: only the class, the rating, the
            # comment and the one-way key that enforces one per student.
            db.session.add_all([
                Feedback(class_id=self.owner_class, rating=5,
                         comment="Clear lectures", submission_key="key-one"),
                Feedback(class_id=self.owner_class, rating=4, submission_key="key-two"),
                Feedback(class_id=self.other_class, rating=2,
                         comment="Not for me", submission_key="key-three"),
            ])
            db.session.commit()
        self.client = app.test_client()

    @staticmethod
    def make_user(username, role):
        user = User(username=username, role=role, name=username.title())
        user.set_password("password1")
        return user

    @staticmethod
    def add_class(instructor_id, name):
        class_ = Class(code=name[:4].upper(), name=name, section="A",
                       instructor_id=instructor_id)
        db.session.add(class_)
        db.session.flush()
        return class_.id

    def login(self, username):
        client = app.test_client()
        login = client.post("/api/login", json={"username": username,
                                                "password": "password1"})
        self.assertEqual(login.status_code, 200)
        consent = client.post("/api/legal-consent", json={"agree_to_policy": True})
        self.assertEqual(consent.status_code, 200)
        return client

    def test_instructor_reads_feedback_for_their_own_classes(self):
        client = self.login("owner")
        response = client.get("/api/feedback")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["scope"], "Instructor")
        self.assertEqual([row["id"] for row in data["classes"]],
                         [self.empty_class, self.owner_class])
        self.assertEqual(data["totals"]["responses"], 2)
        self.assertEqual(data["totals"]["average"], 4.5)
        self.assertEqual(data["totals"]["classes"], 2)
        self.assertEqual(data["totals"]["classes_with_feedback"], 1)
        self.assertEqual(data["total"], 2)
        # A response has no author, and the payload carries no field that could
        # stand in for one.
        for row in data["items"]:
            self.assertNotIn("student", row)
            self.assertNotIn("student_no", row)
        comments = [row["comment"] for row in data["items"]]
        self.assertIn("Clear lectures", comments)
        self.assertIn("", comments)
        self.assertTrue(all(row["class"] == "Owned" for row in data["items"]))

    def test_instructor_cannot_read_another_instructors_class(self):
        client = self.login("owner")
        response = client.get(f"/api/feedback?class_id={self.other_class}")

        self.assertEqual(response.status_code, 403)
        self.assertIn("own classes", response.get_json()["error"])

    def test_student_cannot_read_feedback(self):
        client = self.login("student")
        response = client.get("/api/feedback")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"], "Forbidden")

    def test_signed_out_caller_is_refused(self):
        response = app.test_client().get("/api/feedback")

        self.assertEqual(response.status_code, 401)

    def test_administrator_cannot_read_feedback(self):
        # Feedback is the instructor's. The refusal is the endpoint's, not a
        # hidden link, so an Administrator gets nothing here.
        client = self.login("admin")
        response = client.get("/api/feedback")

        self.assertEqual(response.status_code, 403)

    def test_instructor_can_filter_to_one_of_their_classes(self):
        client = self.login("owner")
        filtered = client.get(f"/api/feedback?class_id={self.owner_class}")
        self.assertEqual(filtered.status_code, 200)
        single = filtered.get_json()
        self.assertEqual(single["selected_class_id"], self.owner_class)
        self.assertEqual(single["totals"]["responses"], 2)
        self.assertEqual(single["totals"]["average"], 4.5)
        self.assertEqual(single["total"], 2)
        # Both responses are for the owned class; the other class's comment is
        # not in this view.
        self.assertEqual(
            sorted(row["comment"] for row in single["items"]),
            ["", "Clear lectures"],
        )

    def test_class_with_no_responses_reports_zero_and_no_average(self):
        client = self.login("owner")
        response = client.get(f"/api/feedback?class_id={self.empty_class}")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["totals"]["responses"], 0)
        self.assertIsNone(data["totals"]["average"])
        self.assertEqual(data["items"], [])
        self.assertEqual(data["total"], 0)
        self.assertFalse(data["has_more"])
        empty = next(row for row in data["classes"] if row["id"] == self.empty_class)
        self.assertEqual(empty["responses"], 0)
        self.assertIsNone(empty["average"])

    def test_instructor_without_classes_gets_an_empty_summary(self):
        client = self.login("spare")
        response = client.get("/api/feedback")

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["classes"], [])
        self.assertEqual(data["items"], [])
        self.assertEqual(data["total"], 0)
        self.assertEqual(data["totals"], {
            "responses": 0,
            "average": None,
            "classes": 0,
            "classes_with_feedback": 0,
        })

    def test_a_class_that_does_not_exist_is_a_404(self):
        client = self.login("owner")
        response = client.get("/api/feedback?class_id=99999")

        self.assertEqual(response.status_code, 404)

    def test_rejects_a_page_below_one(self):
        client = self.login("owner")
        response = client.get("/api/feedback?page=0")

        self.assertEqual(response.status_code, 400)

    def test_submissions_are_paged_fifty_at_a_time(self):
        with app.app_context():
            for index in range(53):
                db.session.add(Feedback(
                    class_id=self.owner_class, rating=(index % 5) + 1,
                    comment=f"Response {index}", submission_key=f"paged-{index}",
                ))
            db.session.commit()

        client = self.login("owner")
        first = client.get(f"/api/feedback?class_id={self.owner_class}")
        self.assertEqual(first.status_code, 200)
        page_one = first.get_json()
        self.assertEqual(page_one["total"], 55)
        self.assertEqual(len(page_one["items"]), 50)
        self.assertTrue(page_one["has_more"])
        self.assertEqual(page_one["page"], 1)

        second = client.get(f"/api/feedback?class_id={self.owner_class}&page=2")
        page_two = second.get_json()
        self.assertEqual(len(page_two["items"]), 5)
        self.assertFalse(page_two["has_more"])
        self.assertEqual(page_two["page"], 2)

        seen = {row["id"] for row in page_one["items"]} | {
            row["id"] for row in page_two["items"]
        }
        self.assertEqual(len(seen), 55)


if __name__ == "__main__":
    unittest.main()

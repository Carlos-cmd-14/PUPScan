import csv
import io
import os
import unittest
from datetime import date, datetime

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db
from models import AttendanceRecord, AttendanceSession, Class, Enrollment, User


class ReportTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            self.instructor = self.make_user("instructor", "Instructor")
            other_instructor = self.make_user("other-instructor", "Instructor")
            self.student = self.make_user("student", "Student")
            db.session.add_all([self.instructor, other_instructor, self.student])
            db.session.flush()
            self.class_id = self.add_class(self.instructor.id, "Computing")
            other_class_id = self.add_class(other_instructor.id, "Research")
            self.add_record(self.class_id, self.instructor.id, date(2026, 12, 15), "Present")
            self.add_record(self.class_id, self.instructor.id, date(2026, 12, 14), "Late")
            self.add_record(other_class_id, other_instructor.id, date(2026, 12, 15), "Absent")
            db.session.commit()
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

    def add_record(self, class_id, instructor_id, session_date, status):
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
        db.session.add(AttendanceRecord(
            session_id=session.id,
            student_id=self.student.id,
            status=status,
            recorded_at=datetime.combine(session_date, datetime.min.time()),
        ))

    def test_report_filters_by_subject_and_date_and_includes_overview(self):
        response = self.client.post("/api/reports/csv", json={
            "class_id": self.class_id,
            "date": "2026-12-15",
            "overview": "First prototype session",
        })

        self.assertEqual(response.status_code, 200)
        rows = list(csv.reader(io.StringIO(response.get_data(as_text=True))))
        self.assertEqual(rows[0], ["Subject", "Computing"])
        self.assertEqual(rows[1], ["Date", "2026-12-15"])
        self.assertEqual(rows[2], ["Overview", "First prototype session"])
        self.assertEqual(rows[3][0], "Note")
        self.assertEqual(rows[5], [
            "Student No.", "Surname", "Given Name", "Present", "Late", "Absent",
            "Pending Review", "Attendance %",
        ])
        # One row per student, not one row per scan.
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[6][1], "Student")
        self.assertEqual(rows[6][3:7], ["1", "0", "0", "0"])
        self.assertEqual(rows[6][7], "100.0%")

    def test_csv_prints_an_empty_percentage_when_nothing_was_recorded(self):
        # The student is on the roster but holds no record in the range, so the
        # percentage must not read as a failing 0%.
        with app.app_context():
            idle = User(username="idle", role="Student", name="Idle Zapanta")
            idle.set_password("password1")
            db.session.add(idle)
            db.session.flush()
            db.session.add(Enrollment(
                user_id=idle.id, class_id=self.class_id, active=True
            ))
            db.session.commit()

        response = self.client.post("/api/reports/csv", json={
            "class_id": self.class_id, "date": "2026-12-15",
        })
        rows = list(csv.reader(io.StringIO(response.get_data(as_text=True))))
        idle_row = next(row for row in rows if len(row) > 2 and row[1] == "Zapanta")
        self.assertEqual(idle_row[3:7], ["0", "0", "0", "0"])
        self.assertEqual(idle_row[7], "")

    def test_master_list_renders_one_row_per_student_with_reconciled_totals(self):
        response = self.client.get(
            f"/reports/master-list?class_id={self.class_id}"
            "&from=2026-12-01&to=2026-12-31"
        )
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn("Master List", page)
        self.assertIn("Computing", page)
        # One record in the range: Present. The footer must carry the same count.
        self.assertIn("Totals across 1 students", page)
        self.assertIn('<td class="num">1</td>', page)

    def test_master_list_refuses_another_instructors_subject(self):
        with app.app_context():
            other_class_id = Class.query.filter_by(name="Research").one().id
        response = self.client.get(f"/reports/master-list?class_id={other_class_id}")
        self.assertEqual(response.status_code, 403)

    def test_master_list_without_a_subject_returns_to_the_app(self):
        response = self.client.get("/reports/master-list")
        self.assertEqual(response.status_code, 302)

    def test_instructor_cannot_export_another_instructors_subject(self):
        with app.app_context():
            other_class_id = Class.query.filter_by(name="Research").one().id

        response = self.client.post("/api/reports/csv", json={
            "class_id": other_class_id,
            "date": "2026-12-15",
        })

        self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()

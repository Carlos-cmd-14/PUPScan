import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from sqlalchemy import inspect, text

from app import (
    app, db, ensure_class_year_level_column, ensure_enrollment_status_column,
    infer_year_level,
)
from models import User


class SubjectCatalogTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            instructor = User(
                username="instructor", role="Instructor", name="Instructor",
            )
            instructor.set_password("password1")
            admin = User(username="admin", role="Administrator", name="Administrator")
            admin.set_password("password1")
            db.session.add_all([instructor, admin])
            db.session.commit()
            self.instructor_id = instructor.id
        self.client = app.test_client()

    def test_year_level_is_inferred_from_legacy_section(self):
        self.assertEqual(infer_year_level("BSIT 3-1"), "3rd Year")
        self.assertEqual(infer_year_level("Section A"), "Other")

    def test_class_creation_requires_a_year_level(self):
        login = self.client.post("/api/login", json={
            "username": "instructor", "password": "password1",
        })
        self.assertEqual(login.status_code, 200)
        consent = self.client.post(
            "/api/legal-consent", json={"agree_to_policy": True}
        )
        self.assertEqual(consent.status_code, 200)
        data = {
            "code": "IT 101",
            "name": "Introduction to Computing",
            "section": "BSIT 1-1",
            "year_level": "1st Year",
        }

        invalid_response = self.client.post(
            "/api/classes", json={key: value for key, value in data.items() if key != "year_level"}
        )
        self.assertEqual(invalid_response.status_code, 400)

        response = self.client.post("/api/classes", json=data)

        self.assertEqual(response.status_code, 201)
        classes = self.client.get("/api/classes").json
        self.assertEqual(classes[0]["year_level"], "1st Year")

    def test_admin_class_creation_requires_an_active_instructor(self):
        login = self.client.post("/api/login", json={
            "username": "admin", "password": "password1",
        })
        self.assertEqual(login.status_code, 200)
        consent = self.client.post(
            "/api/legal-consent", json={"agree_to_policy": True}
        )
        self.assertEqual(consent.status_code, 200)
        data = {
            "code": "IT 101",
            "name": "Introduction to Computing",
            "section": "BSIT 1-1",
            "year_level": "1st Year",
        }

        missing_instructor = self.client.post("/api/classes", json=data)
        self.assertEqual(missing_instructor.status_code, 400)
        self.assertIn("instructor", missing_instructor.json["error"].lower())

        data["instructor_id"] = str(self.instructor_id)
        response = self.client.post("/api/classes", json=data)
        self.assertEqual(response.status_code, 201)

    def test_existing_database_gets_year_level_column(self):
        with app.app_context():
            db.drop_all()
            db.session.execute(text(
                'CREATE TABLE "class" ('
                "id INTEGER PRIMARY KEY, code VARCHAR(40) NOT NULL, "
                "name VARCHAR(120) NOT NULL, section VARCHAR(40) NOT NULL, "
                "room VARCHAR(60), schedule VARCHAR(120), instructor_id INTEGER)"
            ))
            db.session.commit()

            ensure_class_year_level_column()

            columns = {
                column["name"] for column in inspect(db.engine).get_columns("class")
            }
            self.assertIn("year_level", columns)

    def test_existing_enrollment_table_gets_approved_status(self):
        with app.app_context():
            db.drop_all()
            db.session.execute(text(
                'CREATE TABLE "enrollment" ('
                "id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, "
                "class_id INTEGER NOT NULL, active BOOLEAN NOT NULL)"
            ))
            db.session.execute(text(
                'INSERT INTO "enrollment" (id, user_id, class_id, active) '
                "VALUES (1, 2, 3, 1)"
            ))
            db.session.commit()

            ensure_enrollment_status_column()

            status = db.session.execute(
                text('SELECT status FROM "enrollment" WHERE id = 1')
            ).scalar_one()
            self.assertEqual(status, "approved")


if __name__ == "__main__":
    unittest.main()

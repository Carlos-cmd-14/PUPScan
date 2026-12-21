import io
import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from PIL import Image

from app import app, db
from models import User


class ProfileTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            self.student = self.make_user(
                "student", "Student", "Test Student", "2024-00124"
            )
            self.admin = self.make_user("admin", "Administrator", "Admin")
            db.session.add_all([self.student, self.admin])
            db.session.commit()
            self.student_id = self.student.id
        self.client = app.test_client()
        self.login_and_accept("student")

    @staticmethod
    def make_user(username, role, name, student_id=None):
        user = User(
            username=username, role=role, name=name, student_id=student_id
        )
        user.set_password("current-password")
        return user

    @staticmethod
    def image_data(image_format="PNG"):
        output = io.BytesIO()
        Image.new("RGB", (20, 20), color="purple").save(output, format=image_format)
        return output.getvalue()

    def login_and_accept(self, username):
        login = self.client.post("/api/login", json={
            "username": username, "password": "current-password",
        })
        self.assertEqual(login.status_code, 200)
        consent = self.client.post(
            "/api/legal-consent", json={"agree_to_policy": True}
        )
        self.assertEqual(consent.status_code, 200)

    @staticmethod
    def certificate_data():
        """Bytes that are a PDF as far as the uploader is concerned, with no text
        layer to read: the app accepts it and pre-fills nothing, which is the
        case this test is about. It carries no term, so nothing is refused."""
        return b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< >>\n%%EOF\n"

    def test_cor_upload_awaits_review(self):
        before = self.client.get("/api/profile")
        self.assertFalse(before.json["cor_uploaded"])
        upload = self.client.post("/api/profile/cor", data={
            "file": (io.BytesIO(self.certificate_data()), "registration.pdf"),
        })

        self.assertEqual(upload.status_code, 200)
        # An upload is not a verification any more: it waits for an Administrator.
        self.assertTrue(upload.json["verified"])
        profile = self.client.get("/api/profile")
        self.assertTrue(profile.json["cor_uploaded"])
        self.assertEqual(profile.json["verification_label"], "Awaiting review")
        self.assertEqual(profile.json["cor_status"], "awaiting")
        self.assertTrue(self.client.get("/api/dashboard").json["cor_uploaded"])

    def test_invalid_certificate_content_is_rejected(self):
        response = self.client.post("/api/profile/cor", data={
            "file": (io.BytesIO(b"not a PDF"), "registration.pdf"),
        })

        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.client.get("/api/profile").json["cor_uploaded"])

    def test_profile_picture_is_normalized_and_retrievable(self):
        upload = self.client.post("/api/profile/photo", data={
            "file": (io.BytesIO(self.image_data()), "portrait.png"),
        })

        self.assertEqual(upload.status_code, 200)
        photo = self.client.get("/api/profile/photo")
        self.assertEqual(photo.status_code, 200)
        self.assertEqual(photo.mimetype, "image/jpeg")
        self.assertEqual(photo.headers["X-Content-Type-Options"], "nosniff")

    def test_profile_credentials_require_current_password(self):
        denied = self.client.put("/api/profile", json={
            "username": "new-student",
            "current_password": "wrong-password",
        })
        self.assertEqual(denied.status_code, 403)

        updated = self.client.put("/api/profile", json={
            "username": "new-student",
            "current_password": "current-password",
            "new_password": "replacement-password",
        })
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json["username"], "new-student")
        self.assertEqual(self.client.get("/api/profile").json["username"], "new-student")

    def test_only_administrators_can_download_student_cor(self):
        self.client.post("/api/profile/cor", data={
            "file": (io.BytesIO(self.certificate_data()), "registration.pdf"),
        })
        denied = self.client.get(f"/api/users/{self.student_id}/cor")
        self.assertEqual(denied.status_code, 403)

        self.client.post("/api/logout", json={})
        self.login_and_accept("admin")
        self.assertEqual(
            self.client.get("/api/dashboard").json["cor_uploaded_students"], 1
        )
        students = self.client.get("/api/users?role=Student").json
        self.assertTrue(students[0]["cor_uploaded"])
        allowed = self.client.get(f"/api/users/{self.student_id}/cor")
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.mimetype, "application/pdf")
        self.assertIn("attachment", allowed.headers["Content-Disposition"])


if __name__ == "__main__":
    unittest.main()

import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from app import create_app, normalize_database_url


class HostConfigurationTests(unittest.TestCase):
    def test_legacy_postgres_url_is_normalized_for_sqlalchemy(self):
        self.assertEqual(
            normalize_database_url("postgres://user:pass@host/db"),
            "postgresql://user:pass@host/db",
        )

    def test_psycopg_three_url_uses_installed_psycopg_two_driver(self):
        self.assertEqual(
            normalize_database_url("postgresql+psycopg://user:pass@host/db"),
            "postgresql+psycopg2://user:pass@host/db",
        )

    def test_production_requires_a_secret_key(self):
        original_vercel = os.environ.get("RENDER")
        original_secret = os.environ.get("PUPSCAN_SECRET_KEY")
        original_database_url = os.environ.get("DATABASE_URL")
        os.environ["RENDER"] = "1"
        os.environ.pop("PUPSCAN_SECRET_KEY", None)
        os.environ["DATABASE_URL"] = "postgresql://user:pass@host/db"
        try:
            with self.assertRaisesRegex(ValueError, "PUPSCAN_SECRET_KEY"):
                create_app()
        finally:
            self.restore_environment("RENDER", original_vercel)
            self.restore_environment("PUPSCAN_SECRET_KEY", original_secret)
            self.restore_environment("DATABASE_URL", original_database_url)

    def test_production_rejects_ephemeral_sqlite(self):
        original_vercel = os.environ.get("RENDER")
        original_secret = os.environ.get("PUPSCAN_SECRET_KEY")
        original_database_url = os.environ.get("DATABASE_URL")
        os.environ["RENDER"] = "1"
        os.environ["PUPSCAN_SECRET_KEY"] = "test-secret"
        os.environ["DATABASE_URL"] = "sqlite://"
        try:
            with self.assertRaisesRegex(ValueError, "persistent PostgreSQL"):
                create_app()
        finally:
            self.restore_environment("RENDER", original_vercel)
            self.restore_environment("PUPSCAN_SECRET_KEY", original_secret)
            self.restore_environment("DATABASE_URL", original_database_url)

    def test_local_app_serves_assets_from_public_directory(self):
        test_client = create_app().test_client()

        for path in (
            "/static/app.js", "/static/styles.css", "/static/favicon.png", "/image.png"
        ):
            with self.subTest(path=path):
                response = test_client.get(path)
                try:
                    self.assertEqual(response.status_code, 200)
                finally:
                    response.close()

    @staticmethod
    def restore_environment(name, value):
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


if __name__ == "__main__":
    unittest.main()

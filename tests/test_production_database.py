import importlib
import os
import unittest
from unittest import mock

os.environ["DATABASE_URL"] = "sqlite://"

pupscan_app = importlib.import_module("app")


class ProductionDatabaseGuardTests(unittest.TestCase):
    def test_a_hosted_deployment_without_database_url_refuses_to_start(self):
        environment = {"RENDER": "true", "PUPSCAN_SECRET_KEY": "x" * 32}
        with mock.patch.dict(os.environ, environment, clear=False):
            os.environ.pop("DATABASE_URL", None)
            with self.assertRaises(ValueError) as raised:
                pupscan_app.create_app()
        self.assertIn("DATABASE_URL", str(raised.exception))

    def test_a_hosted_deployment_refuses_a_sqlite_database(self):
        # A sqlite file on a host is deleted with the container, so the app must
        # refuse it rather than look healthy until the next deploy.
        environment = {"RENDER": "true", "DATABASE_URL": "sqlite://",
                       "PUPSCAN_SECRET_KEY": "x" * 32}
        with mock.patch.dict(os.environ, environment, clear=False):
            with self.assertRaises(ValueError) as raised:
                pupscan_app.create_app()
        self.assertIn("persistent PostgreSQL", str(raised.exception))

    def test_a_hosted_deployment_refuses_a_generated_secret_key(self):
        environment = {"RENDER": "true", "DATABASE_URL": "postgresql://user:pass@host/db"}
        with mock.patch.dict(os.environ, environment, clear=False):
            os.environ.pop("PUPSCAN_SECRET_KEY", None)
            with self.assertRaises(ValueError) as raised:
                pupscan_app.create_app()
        self.assertIn("PUPSCAN_SECRET_KEY", str(raised.exception))

    def test_local_development_keeps_the_sqlite_fallback(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DATABASE_URL", None)
            for key in ("RENDER", "RENDER_SERVICE_ID", "PUPSCAN_ENV", "FLASK_ENV"):
                os.environ.pop(key, None)
            built = pupscan_app.create_app()
        self.assertIn("pupscan.db", built.config["SQLALCHEMY_DATABASE_URI"])


if __name__ == "__main__":
    unittest.main()

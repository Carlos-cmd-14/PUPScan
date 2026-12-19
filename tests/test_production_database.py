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

    def test_a_hosted_deployment_with_database_url_starts(self):
        environment = {"RENDER": "true", "DATABASE_URL": "sqlite://",
                       "PUPSCAN_SECRET_KEY": "x" * 32}
        with mock.patch.dict(os.environ, environment, clear=False):
            built = pupscan_app.create_app()
        self.assertTrue(built.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite"))

    def test_local_development_keeps_the_sqlite_fallback(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DATABASE_URL", None)
            for key in ("RENDER", "RENDER_SERVICE_ID", "PUPSCAN_ENV", "FLASK_ENV"):
                os.environ.pop(key, None)
            built = pupscan_app.create_app()
        self.assertIn("pupscan.db", built.config["SQLALCHEMY_DATABASE_URI"])


if __name__ == "__main__":
    unittest.main()

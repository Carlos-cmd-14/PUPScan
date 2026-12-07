import os
import tempfile
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from app import create_app


class HttpsConfigurationTests(unittest.TestCase):
    def test_certificate_and_key_enable_https_cookie_setting(self):
        original_cert = os.environ.get("PUPSCAN_TLS_CERT")
        original_key = os.environ.get("PUPSCAN_TLS_KEY")
        with tempfile.TemporaryDirectory() as directory:
            cert_path = os.path.join(directory, "cert.pem")
            key_path = os.path.join(directory, "key.pem")
            with open(cert_path, "w", encoding="ascii") as cert_file:
                cert_file.write("certificate")
            with open(key_path, "w", encoding="ascii") as key_file:
                key_file.write("private key")
            os.environ["PUPSCAN_TLS_CERT"] = cert_path
            os.environ["PUPSCAN_TLS_KEY"] = key_path
            try:
                configured_app = create_app()
                self.assertTrue(configured_app.config["SESSION_COOKIE_SECURE"])
                self.assertEqual(configured_app.config["TLS_CERT_FILE"], cert_path)
                self.assertEqual(configured_app.config["TLS_KEY_FILE"], key_path)
            finally:
                self.restore_environment("PUPSCAN_TLS_CERT", original_cert)
                self.restore_environment("PUPSCAN_TLS_KEY", original_key)

    def test_certificate_and_key_must_be_configured_together(self):
        original_cert = os.environ.get("PUPSCAN_TLS_CERT")
        original_key = os.environ.get("PUPSCAN_TLS_KEY")
        os.environ["PUPSCAN_TLS_CERT"] = "missing-cert.pem"
        os.environ.pop("PUPSCAN_TLS_KEY", None)
        try:
            with self.assertRaisesRegex(ValueError, "Set both"):
                create_app()
        finally:
            self.restore_environment("PUPSCAN_TLS_CERT", original_cert)
            self.restore_environment("PUPSCAN_TLS_KEY", original_key)

    @staticmethod
    def restore_environment(name, value):
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


if __name__ == "__main__":
    unittest.main()

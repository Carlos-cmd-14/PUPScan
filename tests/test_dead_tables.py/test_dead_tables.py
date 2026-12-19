import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from sqlalchemy import inspect, text

from app import app, db, drop_dead_tables
from models import AuditLog


class DeadTableDropTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()

    def test_the_three_tables_are_dropped_and_their_counts_recorded(self):
        with app.app_context():
            with db.engine.begin() as connection:
                connection.execute(text("CREATE TABLE qr_token (id INTEGER)"))
                connection.execute(text("CREATE TABLE pulse_session (id INTEGER)"))
                connection.execute(text("CREATE TABLE pulse_event (id INTEGER)"))
                connection.execute(text("INSERT INTO pulse_session (id) VALUES (7)"))
            report = drop_dead_tables()
            self.assertEqual(report, {"qr_token": 0, "pulse_session": 1, "pulse_event": 0})
            remaining = set(inspect(db.engine).get_table_names())
            for table in ("qr_token", "pulse_session", "pulse_event"):
                self.assertNotIn(table, remaining)
            entry = AuditLog.query.filter_by(action="dead_tables_dropped").one()
            self.assertIn("pulse_session=1", entry.details)

    def test_a_second_run_reports_nothing_and_writes_no_audit_row(self):
        with app.app_context():
            with db.engine.begin() as connection:
                connection.execute(text("CREATE TABLE qr_token (id INTEGER)"))
            drop_dead_tables()
            again = drop_dead_tables()
            self.assertEqual(again, {"qr_token": None, "pulse_session": None, "pulse_event": None})
            self.assertEqual(AuditLog.query.filter_by(action="dead_tables_dropped").count(), 1)


if __name__ == "__main__":
    unittest.main()

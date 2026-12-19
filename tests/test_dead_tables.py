import os
import unittest
from unittest.mock import patch

os.environ["DATABASE_URL"] = "sqlite://"

from sqlalchemy import inspect, text

from app import app, db, drop_dead_tables, dead_table_drop_order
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
            entry = (AuditLog.query.filter_by(action="dead_tables_dropped")
                     .order_by(AuditLog.id.desc()).first())
            self.assertIn("pulse_session=1", entry.details)

    def test_a_second_run_reports_nothing_and_writes_no_audit_row(self):
        with app.app_context():
            with db.engine.begin() as connection:
                connection.execute(text("CREATE TABLE qr_token (id INTEGER)"))
            drop_dead_tables()
            again = drop_dead_tables()
            self.assertEqual(again, {"qr_token": None, "pulse_session": None, "pulse_event": None})
            self.assertEqual(AuditLog.query.filter_by(action="dead_tables_dropped").count(), 1)


class _FakeInspector:
    """Stands in for SQLAlchemy's inspector so the order can be read directly."""

    def __init__(self, tables, keys):
        self._tables = set(tables)
        self._keys = keys

    def has_table(self, name):
        return name in self._tables

    def get_foreign_keys(self, name):
        return self._keys.get(name, [])


class DeadTableOrderTests(unittest.TestCase):
    def test_a_child_is_dropped_before_the_parent_it_points_at(self):
        inspector = _FakeInspector(
            ("qr_token", "pulse_session", "pulse_event"),
            {"pulse_event": [{"referred_table": "pulse_session"}]},
        )
        order = dead_table_drop_order(inspector)
        self.assertLess(order.index("pulse_event"), order.index("pulse_session"))
        self.assertEqual(sorted(order), ["pulse_event", "pulse_session", "qr_token"])

    def test_only_tables_that_exist_are_ordered(self):
        inspector = _FakeInspector(("qr_token",), {})
        self.assertEqual(dead_table_drop_order(inspector), ["qr_token"])

    def test_a_table_that_will_not_drop_does_not_stop_the_run(self):
        with app.app_context():
            with db.engine.begin() as connection:
                connection.execute(text("CREATE TABLE qr_token (id INTEGER)"))
                connection.execute(text("CREATE TABLE pulse_session (id INTEGER)"))
                connection.execute(text("CREATE TABLE pulse_event (id INTEGER)"))
                connection.execute(text("INSERT INTO pulse_session (id) VALUES (3)"))
            import app as app_module
            real_drop = app_module._drop_table

            def refuse_pulse_session(table):
                if table == "pulse_session":
                    raise RuntimeError("dependent objects")
                return real_drop(table)

            with patch("app._drop_table", side_effect=refuse_pulse_session):
                report = drop_dead_tables()  # must not raise
            self.assertEqual(report, {"qr_token": 0, "pulse_session": 1, "pulse_event": 0})
            remaining = set(inspect(db.engine).get_table_names())
            self.assertIn("pulse_session", remaining)
            self.assertNotIn("pulse_event", remaining)
            entry = (AuditLog.query.filter_by(action="dead_tables_dropped")
                     .order_by(AuditLog.id.desc()).first())
            self.assertIn("pulse_session=1", entry.details)
            self.assertIn("failed: pulse_session", entry.details)


if __name__ == "__main__":
    unittest.main()

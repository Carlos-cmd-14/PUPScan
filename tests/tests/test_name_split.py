import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from app import app, db, backfill_user_names, name_sort_key, split_full_name
from models import User


class SplitTests(unittest.TestCase):
    def test_a_compound_surname_stays_together(self):
        self.assertEqual(split_full_name("Juan Dela Cruz"), ("Dela Cruz", "Juan", False))
        self.assertEqual(split_full_name("Juan de la Cruz"), ("de la Cruz", "Juan", False))
        self.assertEqual(split_full_name("Ana Marie Dela Cruz"), ("Dela Cruz", "Ana Marie", False))
        self.assertEqual(split_full_name("Maria Sta. Ana"), ("Sta. Ana", "Maria", False))

    def test_a_middle_name_before_the_surname_is_kept_with_the_given_name(self):
        self.assertEqual(split_full_name("Juan Dela Cruz Santos"), ("Santos", "Juan Dela Cruz", False))

    def test_the_comma_form_is_read_not_guessed(self):
        self.assertEqual(split_full_name("Santos, Juan"), ("Santos", "Juan", False))
        self.assertEqual(split_full_name("Dela Cruz, Maria"), ("Dela Cruz", "Maria", False))

    def test_surname_first_without_a_comma_is_flagged(self):
        surname, given, uncertain = split_full_name("Dela Cruz Maria")
        self.assertEqual((surname, given), ("Dela Cruz", "Maria"))
        self.assertTrue(uncertain)

    def test_a_one_word_name_is_flagged(self):
        self.assertEqual(split_full_name("Maria"), ("Maria", "", True))

    def test_a_suffix_does_not_flag_the_row(self):
        self.assertEqual(split_full_name("Jose Delos Reyes Jr."), ("Delos Reyes", "Jose", False))

    def test_a_long_run_of_names_is_flagged_but_still_filled(self):
        surname, given, uncertain = split_full_name("Juan Miguel Santos Reyes Cruz")
        self.assertEqual(surname, "Cruz")
        self.assertTrue(uncertain)

    def test_a_flagged_row_sorts_on_the_full_name(self):
        flagged = User(name="Dela Cruz Maria", surname="Dela Cruz", given_name="Maria",
                       name_split_uncertain=True)
        confident = User(name="Juan Dela Cruz", surname="Dela Cruz", given_name="Juan",
                         name_split_uncertain=False)
        self.assertEqual(name_sort_key(flagged), "dela cruz maria")
        self.assertEqual(name_sort_key(confident), "dela cruz")


class BackfillTests(unittest.TestCase):
    def setUp(self):
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with app.app_context():
            db.drop_all()
            db.create_all()
            for username, name in [
                ("a", "Juan Dela Cruz"),
                ("b", "Maria Santos"),
                ("c", "Reyes"),
                ("d", "Dela Cruz Maria"),
            ]:
                user = User(username=username, role="Student", name=name)
                user.set_password("password1")
                db.session.add(user)
            db.session.commit()

    def test_backfill_fills_every_row_and_reports_the_uncertain_ones(self):
        with app.app_context():
            report = backfill_user_names()
            self.assertEqual(report["backfilled"], 4)
            self.assertEqual(report["flagged"], 2)
            names = sorted(sample["name"] for sample in report["samples"])
            self.assertEqual(names, ["Dela Cruz Maria", "Reyes"])
            juan = User.query.filter_by(username="a").one()
            self.assertEqual((juan.surname, juan.given_name), ("Dela Cruz", "Juan"))
            self.assertFalse(juan.name_split_uncertain)

    def test_backfill_is_idempotent(self):
        with app.app_context():
            backfill_user_names()
            again = backfill_user_names()
            self.assertEqual(again["backfilled"], 0)


if __name__ == "__main__":
    unittest.main()

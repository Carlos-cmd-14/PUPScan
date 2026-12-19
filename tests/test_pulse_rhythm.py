import os
import unittest

os.environ["DATABASE_URL"] = "sqlite://"

from app import (PULSE_LONG_GAPS, PULSE_SHORT_GAPS, app, db,
                 pulse_pattern_for_challenge)


class RhythmSpaceTests(unittest.TestCase):
    def test_no_two_gaps_in_a_band_are_closer_than_the_tolerance(self):
        tolerance = app.config["PULSE_TOLERANCE_MS"]
        for band in (PULSE_SHORT_GAPS, PULSE_LONG_GAPS):
            ordered = sorted(band)
            for left, right in zip(ordered, ordered[1:]):
                self.assertGreater(right - left, tolerance)

    def test_the_space_is_far_larger_than_before(self):
        patterns = {
            (a, b, c)
            for a in PULSE_SHORT_GAPS
            for b in PULSE_LONG_GAPS
            for c in PULSE_SHORT_GAPS
        }
        self.assertGreaterEqual(len(patterns), 125)

    def test_a_replaced_rhythm_is_never_the_previous_one(self):
        previous = [600, 2400, 600]
        for _ in range(400):
            self.assertNotEqual(pulse_pattern_for_challenge(previous), previous)

    def test_the_first_rhythm_of_a_session_can_be_anything(self):
        pattern = pulse_pattern_for_challenge(None)
        self.assertEqual(len(pattern), 3)
        self.assertIn(pattern[0], PULSE_SHORT_GAPS)
        self.assertIn(pattern[1], PULSE_LONG_GAPS)


if __name__ == "__main__":
    unittest.main()

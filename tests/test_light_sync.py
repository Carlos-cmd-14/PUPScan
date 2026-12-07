import os
import unittest
from datetime import datetime

os.environ["DATABASE_URL"] = "sqlite://"

from app import parse_pulse_settings, utc_isoformat


class LightSyncSafetyTests(unittest.TestCase):
    def test_safe_boundary_settings_are_accepted(self):
        self.assertEqual(
            parse_pulse_settings({
                "frequency": 2,
                "flash_duration": 400,
                "pulse_count": 20,
            }),
            (2, 400, 20),
        )

    def test_high_frequency_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "0.2-2 Hz"):
            parse_pulse_settings({
                "frequency": 5,
                "flash_duration": 200,
                "pulse_count": 3,
            })

    def test_flash_duration_over_safe_limit_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "0.2-2 Hz"):
            parse_pulse_settings({
                "frequency": 1,
                "flash_duration": 401,
                "pulse_count": 3,
            })


class UtcTimestampTests(unittest.TestCase):
    def test_naive_utc_timestamp_is_serialized_with_timezone(self):
        self.assertEqual(
            utc_isoformat(datetime(2026, 12, 7, 6, 0)),
            "2026-12-07T06:00:00+00:00",
        )


if __name__ == "__main__":
    unittest.main()

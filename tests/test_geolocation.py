import os
import unittest

# app.py creates its Flask app at import time; keep test startup off the local database.
os.environ["DATABASE_URL"] = "sqlite://"

from app import classify_location


CAMPUS_LATITUDE = 14.699749
CAMPUS_LONGITUDE = 121.0821838


class LocationClassificationTests(unittest.TestCase):
    def test_location_well_inside_geofence_is_verified(self):
        result, distance = classify_location(
            CAMPUS_LATITUDE, CAMPUS_LONGITUDE, 5,
            CAMPUS_LATITUDE, CAMPUS_LONGITUDE, 100,
        )

        self.assertEqual(result, "verified")
        self.assertEqual(distance, 0)

    def test_location_clearly_outside_geofence_is_flagged(self):
        result, distance = classify_location(
            CAMPUS_LATITUDE, CAMPUS_LONGITUDE + 0.002, 5,
            CAMPUS_LATITUDE, CAMPUS_LONGITUDE, 100,
        )

        self.assertEqual(result, "outside")
        self.assertGreater(distance, 150)

    def test_accuracy_that_overlaps_geofence_boundary_requires_review(self):
        result, distance = classify_location(
            CAMPUS_LATITUDE, CAMPUS_LONGITUDE + 0.00095, 10,
            CAMPUS_LATITUDE, CAMPUS_LONGITUDE, 100,
        )

        self.assertEqual(result, "uncertain")
        self.assertLessEqual(distance - 10, 100)
        self.assertGreater(distance + 10, 100)


if __name__ == "__main__":
    unittest.main()

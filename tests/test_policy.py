# [261130][cc] Tests for the "Garmin changes win, dreeve edits are kept" policy.
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from garmin_meta_sync import decide, heartbeat_target, wanted_description  # noqa: E402


class Policy(unittest.TestCase):
    def test_equal_is_noop(self):
        self.assertFalse(decide("name", "A", "A", False, {}))

    def test_first_sync_writes(self):
        self.assertTrue(decide("name", "Morning trail", "Afternoon Run", False, {}))

    def test_garmin_edit_writes(self):
        self.assertTrue(decide("name", "New", "Old", True, {"name": "Old"}))

    def test_dreeve_edit_kept(self):
        self.assertFalse(decide("name", "Garmin", "Edited in dreeve", True, {"name": "Garmin"}))

    def test_none_current_counts_as_empty(self):
        self.assertFalse(decide("description", "", None, False, {}))


class Description(unittest.TestCase):
    def test_with_text_and_link(self):
        self.assertEqual(wanted_description({"activityId": 1, "description": " hi "}, True),
                         "hi\n\nGarmin Connect: https://connect.garmin.com/app/activity/1")

    def test_link_only(self):
        self.assertEqual(wanted_description({"activityId": 1, "description": None}, True),
                         "Garmin Connect: https://connect.garmin.com/app/activity/1")

    def test_no_link(self):
        self.assertEqual(wanted_description({"activityId": 1, "description": "x"}, False), "x")


class Heartbeat(unittest.TestCase):
    # [261202][cc] Success pings the URL as is; failure pings <url>/fail.
    def test_success_url(self):
        self.assertEqual(heartbeat_target("https://hb.example/api/v1/heartbeat/abc", True),
                         "https://hb.example/api/v1/heartbeat/abc")

    def test_fail_url(self):
        self.assertEqual(heartbeat_target("https://hb.example/api/v1/heartbeat/abc/", False),
                         "https://hb.example/api/v1/heartbeat/abc/fail")


if __name__ == "__main__":
    unittest.main()

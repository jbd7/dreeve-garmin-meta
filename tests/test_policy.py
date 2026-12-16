# [261130][cc] Tests for the "Garmin changes win, dreeve edits are kept" policy.
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import tempfile  # noqa: E402
import types  # noqa: E402
from unittest import mock  # noqa: E402

import garmin_meta_sync  # noqa: E402
from garmin_meta_sync import decide, gate_decision, heartbeat_target, run_gate, wanted_description  # noqa: E402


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

    # [261216][cc] Pings sent for a series of cycle results (True = success ping, False = /fail).
    def pings(self, results, once=False):
        cfg = types.SimpleNamespace(failures=0, once=once)
        with mock.patch.object(garmin_meta_sync, "ping_heartbeat") as ping:
            for ok in results:
                garmin_meta_sync.report_health(cfg, ok)
        return [c.args[1] for c in ping.call_args_list]

    def test_short_outage_is_silent(self):
        self.assertEqual(self.pings([True, False, False, True]), [True, True])

    def test_third_failure_in_a_row_alerts(self):
        self.assertEqual(self.pings([False, False, False, False, True]), [False, False, True])

    def test_success_resets_the_count(self):
        self.assertEqual(self.pings([False, False, True, False, False]), [True])

    def test_once_alerts_immediately(self):
        self.assertEqual(self.pings([False], once=True), [False])


class TokenError(unittest.TestCase):
    # [261216][cc] The key hint appears only when Garmin rejects the key.
    def message(self, status):
        with mock.patch.object(garmin_meta_sync, "http", return_value=(status, "")):
            with self.assertRaises(RuntimeError) as ctx:
                garmin_meta_sync.Garmin("k")._token()
        return str(ctx.exception)

    def test_hint_only_on_rejected_key(self):
        for status in (401, 403):
            self.assertIn("expired or revoked", self.message(status))
        for status in (429, 500, 504):
            self.assertEqual(self.message(status), f"Garmin token request failed (HTTP {status})")


def detail(lat, start="2026-12-02T19:16:45.0"):
    return {"summaryDTO": {"startLatitude": lat, "startLongitude": None if lat is None else 2.0, "startTimeLocal": start}}


class GateDecision(unittest.TestCase):
    # [261202][cc] GPS = start position present; rename = garmin_YYMMDD_<original>.
    def test_gps_and_rename(self):
        self.assertEqual(gate_decision("123.fit", detail(48.1), True), (True, "garmin_261202_123.fit"))

    def test_no_gps(self):
        self.assertEqual(gate_decision("123.fit", detail(None), True), (False, "garmin_261202_123.fit"))

    def test_no_rename(self):
        self.assertEqual(gate_decision("123.fit", detail(48.1), False), (True, "123.fit"))

    def test_already_prefixed_kept(self):
        self.assertEqual(gate_decision("garmin_261202_123.fit", detail(1.0), True)[1], "garmin_261202_123.fit")

    def test_missing_date_raises(self):
        with self.assertRaises(ValueError):
            gate_decision("123.fit", {"summaryDTO": {"startLatitude": 1.0, "startLongitude": 1.0}}, True)


class FakeGarmin:
    def __init__(self, details):
        self.details = details

    def get_activity(self, activity_id):
        d = self.details[activity_id]
        if isinstance(d, Exception):
            raise d
        return d


class Gate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        w = self.tmp.name
        self.cfg = types.SimpleNamespace(watch_dir=w, incoming_dir=os.path.join(w, "incoming"),
                                         no_gps_dir=os.path.join(w, "no-gps"), gate_rename=True,
                                         dry_run=False, warned=set())
        os.makedirs(self.cfg.incoming_dir)
        os.makedirs(self.cfg.no_gps_dir)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, data=b"x"):
        with open(os.path.join(self.cfg.incoming_dir, name), "wb") as f:
            f.write(data)

    def ls(self, sub=""):
        return sorted(n for n in os.listdir(os.path.join(self.tmp.name, sub)) if not os.path.isdir(os.path.join(self.tmp.name, sub, n)))

    def test_routes_and_renames(self):
        self.put("1.fit"); self.put("2_1.fit"); self.put(".3.fit.part"); self.put("notes.txt")
        ok = run_gate(self.cfg, FakeGarmin({"1": detail(48.0), "2": detail(None)}))
        self.assertTrue(ok)
        self.assertEqual(self.ls(), ["garmin_261202_1.fit"])
        self.assertEqual(self.ls("no-gps"), ["garmin_261202_2_1.fit"])
        self.assertEqual(self.ls("incoming"), [".3.fit.part", "notes.txt"])

    def test_never_overwrites(self):
        with open(os.path.join(self.tmp.name, "garmin_261202_1.fit"), "wb") as f:
            f.write(b"old")
        self.put("1.fit", b"new")
        self.assertFalse(run_gate(self.cfg, FakeGarmin({"1": detail(48.0)})))
        with open(os.path.join(self.tmp.name, "garmin_261202_1.fit"), "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertEqual(self.ls("incoming"), ["1.fit"])

    def test_garmin_error_and_unknown_stay(self):
        self.put("1.fit"); self.put("2.fit")
        self.assertFalse(run_gate(self.cfg, FakeGarmin({"1": RuntimeError("down"), "2": None})))
        self.assertEqual(self.ls("incoming"), ["1.fit", "2.fit"])

    def test_dry_run_moves_nothing(self):
        self.cfg.dry_run = True
        self.put("1.fit")
        run_gate(self.cfg, FakeGarmin({"1": detail(48.0)}))
        self.assertEqual(self.ls("incoming"), ["1.fit"])


if __name__ == "__main__":
    unittest.main()

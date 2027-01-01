# Tests for the "Garmin changes win, dreeve edits are kept" policy.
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
    # Success pings the URL as is; failure pings <url>/fail.
    def test_success_url(self):
        self.assertEqual(heartbeat_target("https://hb.example/api/v1/heartbeat/abc", True),
                         "https://hb.example/api/v1/heartbeat/abc")

    def test_fail_url(self):
        self.assertEqual(heartbeat_target("https://hb.example/api/v1/heartbeat/abc/", False),
                         "https://hb.example/api/v1/heartbeat/abc/fail")

    # Pings sent for a series of cycle results (True = success ping, False = /fail).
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
    # The key hint appears only when Garmin rejects the key.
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


def detail(lat, start="2026-01-02T10:00:00.0"):
    return {"summaryDTO": {"startLatitude": lat, "startLongitude": None if lat is None else 20.0, "startTimeLocal": start}}


class OutageRetry(unittest.TestCase):
    """main() on a fake clock: when cycles run, and what reaches the heartbeat monitor."""

    def simulate(self, outcomes, hours, gate=None):
        """outcomes: one exception or None per cycle, then None. Returns (cycle times, pings)."""
        clock, cycles, pings, outcomes = [0.0], [], [], list(outcomes)

        class Stop(Exception):
            pass

        def sleep(seconds):
            clock[0] += seconds
            if clock[0] >= hours * 3600:
                raise Stop

        def cycle(*_):
            cycles.append(clock[0])
            error = outcomes.pop(0) if outcomes else None
            if error:
                raise error

        env = {"GARMIN_API_KEY": "k", "DREEVE_API_KEY": "k", "META_GATE": "true" if gate else "false"}
        m = garmin_meta_sync
        fake_time = types.SimpleNamespace(time=lambda: clock[0], sleep=sleep)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "argv", ["x"]), \
                mock.patch.object(m, "time", fake_time), mock.patch.object(m, "run_cycle", cycle), \
                mock.patch.object(m, "run_gate", lambda *_: gate(clock[0])), \
                mock.patch.object(m.os, "makedirs"), mock.patch.object(m, "log"), \
                mock.patch.object(m, "ping_heartbeat", lambda cfg, ok: pings.append((clock[0], ok))):
            with self.assertRaises(Stop):
                m.main()
        return cycles, pings

    def down(self, n):
        return [garmin_meta_sync.Unavailable("504")] * n

    def test_recovers_on_first_retry(self):
        cycles, pings = self.simulate(self.down(1), 1.5)
        self.assertEqual(cycles, [0, 300, 3600])
        self.assertEqual(pings, [(300, True), (3600, True)])

    def test_long_outage_backs_off_and_alerts_on_third_regular_cycle(self):
        cycles, pings = self.simulate(self.down(99), 2.5)
        self.assertEqual(cycles[:5], [0, 300, 900, 2100, 3600])
        self.assertEqual(pings, [(7200, False)])

    def test_other_errors_wait_for_the_next_cycle(self):
        cycles, pings = self.simulate([RuntimeError("401")], 1.5)
        self.assertEqual(cycles, [0, 3600])

    def test_gate_error_from_the_outage_clears_on_retry(self):
        cycles, pings = self.simulate(self.down(1), 0.5, gate=lambda now: now >= 300)
        self.assertEqual(cycles, [0, 300])
        self.assertEqual(pings, [(300, True)])

    def test_persistent_gate_error_still_alerts(self):
        _, pings = self.simulate(self.down(1), 2.5, gate=lambda now: False)
        self.assertEqual(pings, [(7200, False)])

    def test_only_5xx_counts_as_an_outage(self):
        for status, outage in ((504, True), (429, False), (401, False)):
            with mock.patch.object(garmin_meta_sync, "http", return_value=(status, "")):
                with self.assertRaises(RuntimeError) as e:
                    garmin_meta_sync.Garmin("k")._token()
            self.assertEqual(isinstance(e.exception, garmin_meta_sync.Unavailable), outage)

    def test_dreeve_still_starting_counts_as_an_outage(self):
        dreeve = garmin_meta_sync.Dreeve("http://127.0.0.1:1", "k")  # nothing listens: refused
        with self.assertRaises(garmin_meta_sync.Unavailable):
            dreeve.list_activities("2026-01-01")
        with mock.patch.object(garmin_meta_sync, "http", return_value=(503, "")):
            with self.assertRaises(garmin_meta_sync.Unavailable):
                dreeve.list_activities("2026-01-01")


class GateDecision(unittest.TestCase):
    # GPS = start position present; rename = garmin_YYMMDD_<original>.
    def test_gps_and_rename(self):
        self.assertEqual(gate_decision("123.fit", detail(10.0), True), (True, "garmin_260102_123.fit"))

    def test_no_gps(self):
        self.assertEqual(gate_decision("123.fit", detail(None), True), (False, "garmin_260102_123.fit"))

    def test_no_rename(self):
        self.assertEqual(gate_decision("123.fit", detail(10.0), False), (True, "123.fit"))

    def test_already_prefixed_kept(self):
        self.assertEqual(gate_decision("garmin_260102_123.fit", detail(1.0), True)[1], "garmin_260102_123.fit")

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
        ok = run_gate(self.cfg, FakeGarmin({"1": detail(10.0), "2": detail(None)}))
        self.assertTrue(ok)
        self.assertEqual(self.ls(), ["garmin_260102_1.fit"])
        self.assertEqual(self.ls("no-gps"), ["garmin_260102_2_1.fit"])
        self.assertEqual(self.ls("incoming"), [".3.fit.part", "notes.txt"])

    def test_never_overwrites(self):
        with open(os.path.join(self.tmp.name, "garmin_260102_1.fit"), "wb") as f:
            f.write(b"old")
        self.put("1.fit", b"new")
        self.assertFalse(run_gate(self.cfg, FakeGarmin({"1": detail(10.0)})))
        with open(os.path.join(self.tmp.name, "garmin_260102_1.fit"), "rb") as f:
            self.assertEqual(f.read(), b"old")
        self.assertEqual(self.ls("incoming"), ["1.fit"])

    def test_garmin_error_and_unknown_stay(self):
        self.put("1.fit"); self.put("2.fit")
        self.assertFalse(run_gate(self.cfg, FakeGarmin({"1": RuntimeError("down"), "2": None})))
        self.assertEqual(self.ls("incoming"), ["1.fit", "2.fit"])

    def test_dry_run_moves_nothing(self):
        self.cfg.dry_run = True
        self.put("1.fit")
        run_gate(self.cfg, FakeGarmin({"1": detail(10.0)}))
        self.assertEqual(self.ls("incoming"), ["1.fit"])


if __name__ == "__main__":
    unittest.main()

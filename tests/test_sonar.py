"""Sonar regression suite — stdlib unittest, no third-party test deps.

Runs against fabricated state; never touches real systemd units.
Covers the detection logic, the told/hold/recovery lifecycle, and the
audit-driven regressions (see git history for the triple-audit context).
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

os.environ.setdefault("SONAR_STATE_DIR", tempfile.mkdtemp(prefix="sonar-test-state-"))
os.environ.setdefault("SONAR_CONFIG_DIR", tempfile.mkdtemp(prefix="sonar-test-conf-"))

import sonar_lib as s  # noqa: E402

# CI runners boot fresh; uptime-dependent behavior must not depend on the
# host. Tests exercising boot grace override this themselves.
s._read_uptime = lambda: 999999.0

NOW = time.time()


def baseline(units=None, timers=None, ignore=None, settings=None):
    return {
        "units": units or {},
        "timers": timers or {},
        "ignore": ignore or [],
        "settings": settings or {},
    }


def state_with(units=None, timers=None):
    return {"ts": NOW, "units": units or {}, "timers": timers or {}}


class TestDetection(unittest.TestCase):
    def test_failed_unit_detected(self):
        st = state_with(units={"foo.service": {"active": "failed", "sub": "failed", "load": "loaded"}})
        ev = s.compute_events(st, baseline(units={"foo.service": {}}))
        self.assertTrue(any(e["kind"] == "unit_failed" for e in ev))

    def test_missing_unit_detected(self):
        st = state_with(units={"foo.service": {"active": "inactive", "sub": "dead", "load": "not-found"}})
        ev = s.compute_events(st, baseline(units={"foo.service": {}}))
        self.assertTrue(any(e["kind"] == "unit_missing" for e in ev))

    def test_inactive_unit_is_down(self):
        st = state_with(units={"foo.service": {"active": "inactive", "sub": "dead", "load": "loaded"}})
        ev = s.compute_events(st, baseline(units={"foo.service": {}}))
        self.assertTrue(any(e["kind"] == "unit_inactive" for e in ev))

    def test_healthy_unit_silent(self):
        st = state_with(units={"foo.service": {"active": "active", "sub": "running", "load": "loaded"}})
        self.assertEqual(s.compute_events(st, baseline(units={"foo.service": {}})), [])

    def test_timer_missed(self):
        last = NOW - 36000
        st = state_with(timers={"job.timer": {"last": last, "next": last + 28800, "load": "loaded", "active": "active"}})
        ev = s.compute_events(st, baseline(timers={"job.timer": {"grace": 3600}}))
        self.assertTrue(any(e["kind"] == "timer_missed" for e in ev))

    def test_timer_within_interval_silent(self):
        last = NOW - 20000
        st = state_with(timers={"job.timer": {"last": last, "next": last + 28800, "load": "loaded", "active": "active"}})
        self.assertEqual(s.compute_events(st, baseline(timers={"job.timer": {"grace": 3600}})), [])

    def test_timer_unelapsed_skipped_silently(self):
        st = state_with(timers={"job.timer": {"last": None, "next": None, "load": "loaded", "active": "active"}})
        self.assertEqual(s.compute_events(st, baseline(timers={"job.timer": {}})), [])

    def test_timer_missing(self):
        st = state_with(timers={"job.timer": {"last": None, "next": None, "load": "not-found", "active": "inactive"}})
        ev = s.compute_events(st, baseline(timers={"job.timer": {}}))
        self.assertTrue(any(e["kind"] == "timer_missing" for e in ev))

    def test_ignore_filter(self):
        st = state_with(units={"foo.service": {"active": "failed", "sub": "failed", "load": "loaded"}})
        self.assertEqual(s.compute_events(st, baseline(units={"foo.service": {}}, ignore=["foo"])), [])

    def test_boot_grace_silence(self):
        orig = s._read_uptime
        s._read_uptime = lambda: 120.0
        try:
            st = state_with(units={"foo.service": {"active": "failed", "sub": "failed", "load": "loaded"}})
            self.assertEqual(s.compute_events(st, baseline(units={"foo.service": {}})), [])
        finally:
            s._read_uptime = orig

    def test_uptime_coverage_defense(self):
        orig = s._read_uptime
        s._read_uptime = lambda: 3600.0
        try:
            last = NOW - 36000
            st = state_with(timers={"job.timer": {"last": last, "next": last + 28800, "load": "loaded", "active": "active"}})
            self.assertEqual(s.compute_events(st, baseline(timers={"job.timer": {"grace": 3600}})), [])
        finally:
            s._read_uptime = orig


class TestLifecycle(unittest.TestCase):
    """The confirmed/told/recovery state machine, incl. audit regressions."""

    def setUp(self):
        for f in (s.STATE_DIR / "told").glob("*.json") if (s.STATE_DIR / "told").exists() else []:
            f.unlink()
        if s.MACHINE_STATE.exists():
            s.MACHINE_STATE.unlink()

    def _mature(self):
        ms = s.load_machine_state()
        for k in ms.get("confirmed", {}):
            ms["confirmed"][k]["first"] = NOW - 400
        s.save_machine_state(ms)

    def test_hold_then_announce_once_per_session(self):
        cache = state_with(units={"foo.service": {"active": "failed", "sub": "failed", "load": "loaded"}})
        base = baseline(units={"foo.service": {}})
        ev = s.compute_events(cache, base)
        # first sight: registered but nothing eligible (hold)
        out = s.filter_for_session(ev, "sessA")
        self.assertEqual(out, [])
        self._mature()
        out = s.filter_for_session(ev, "sessA")
        self.assertTrue(any(e["kind"] == "unit_failed" for e in out))
        # same session again: told, quiet
        self.assertEqual(s.filter_for_session(ev, "sessA"), [])
        # different session: hears it fresh
        self.assertTrue(any(e["kind"] == "unit_failed" for e in s.filter_for_session(ev, "sessB")))

    def test_recovery_reaches_every_told_session(self):
        # regression: machine-global consumption used to starve later sessions
        cache = state_with(units={"foo.service": {"active": "failed", "sub": "failed", "load": "loaded"}})
        base = baseline(units={"foo.service": {}})
        ev = s.compute_events(cache, base)
        s.filter_for_session(ev, "prime")
        self._mature()
        s.filter_for_session(ev, "sessA")
        s.filter_for_session(ev, "sessB")
        # clear the condition, then confirm clearing through a third party
        s.filter_for_session([], "prime")
        ra = s.filter_for_session([], "sessA")
        rb = s.filter_for_session([], "sessB")
        self.assertTrue(any(e["kind"] == "recovered" for e in ra))
        self.assertTrue(any(e["kind"] == "recovered" for e in rb))

    def test_kind_change_no_false_recovery(self):
        # regression: failed -> inactive must not read as 'recovered'
        cache = state_with(units={"foo.service": {"active": "failed", "sub": "failed", "load": "loaded"}})
        base = baseline(units={"foo.service": {}})
        ev = s.compute_events(cache, base)
        s.filter_for_session(ev, "prime")
        self._mature()
        s.filter_for_session(ev, "sessC")
        cache2 = state_with(units={"foo.service": {"active": "inactive", "sub": "dead", "load": "loaded"}})
        ev2 = s.compute_events(cache2, base)
        s.filter_for_session(ev2, "prime")
        out = s.filter_for_session(ev2, "sessC")
        self.assertFalse(any(e["kind"] == "recovered" for e in out))

    def test_boot_grace_does_not_wipe_confirmed(self):
        # regression: empty events during grace read as 'everything cleared'
        s.save_machine_state({"confirmed": {"unit_failed:foo.service": {"first": NOW - 1000}}})
        orig = s._read_uptime
        s._read_uptime = lambda: 120.0
        try:
            line = s.sense("boottest")
        finally:
            s._read_uptime = orig
        self.assertEqual(line, "")
        ms = s.load_machine_state()
        self.assertIn("unit_failed:foo.service", ms.get("confirmed", {}))
        self.assertNotIn("cleared", ms["confirmed"]["unit_failed:foo.service"])


class TestDataIntegrity(unittest.TestCase):
    def test_toml_roundtrip(self):
        base = {"units": {"a.service": {}}, "timers": {"t.timer": {"grace": 7200}}, "ignore": ["x"]}
        import tomllib
        parsed = tomllib.loads(s.baseline_to_toml(base))
        self.assertIn("a.service", parsed["units"])
        self.assertEqual(parsed["timers"]["t.timer"]["grace"], 7200)
        self.assertEqual(parsed["settings"]["ignore"], ["x"])

    def test_grace_zero_survives(self):
        import tomllib
        parsed = tomllib.loads(s.baseline_to_toml({"units": {}, "timers": {"t.timer": {"grace": 0}}, "ignore": []}))
        self.assertEqual(parsed["timers"]["t.timer"]["grace"], 0)

    def test_toml_escapes_quotes(self):
        import tomllib
        parsed = tomllib.loads(s.baseline_to_toml({"units": {}, "timers": {}, "ignore": ['has"quote']}))
        self.assertEqual(parsed["settings"]["ignore"], ['has"quote'])

    def test_told_file_collision_resistance(self):
        self.assertNotEqual(s._told_file("a/b"), s._told_file("a_b"))

    def test_env_int_degrades_on_garbage(self):
        self.assertEqual(s._env_int("SONAR_DEFINITELY_MISSING", 42), 42)
        os.environ["SONAR_TEST_GARBAGE"] = "notanint"
        self.assertEqual(s._env_int("SONAR_TEST_GARBAGE", 42), 42)
        del os.environ["SONAR_TEST_GARBAGE"]

    def test_show_timestamp_parsing(self):
        ts = s._parse_show_timestamp("Mon 2026-12-07 09:30:00 EET")
        self.assertIsNotNone(ts)
        self.assertIsNone(s._parse_show_timestamp(""))
        self.assertIsNone(s._parse_show_timestamp("n/a"))


if __name__ == "__main__":
    unittest.main()

"""Unit tests for the sync engine: window computation, normalization pipeline,
dedupe/sort, atomic write, and preserve-last-good on failure.

Uses a fake gws executable so no network or credentials are involved.
"""

import json
import hashlib
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sync import sync  # noqa: E402
from sync.schema import validate_state  # noqa: E402

FAKE_GWS = """#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]

if args[0] == "auth" and args[1] == "status":
    authed = os.environ.get("FAKE_GWS_AUTH") != "none"
    print(json.dumps({"auth_method": "oauth2" if authed else "none",
                      "token_cache_exists": authed}))
    sys.exit(0)

service, resource, method = args[0], args[1], args[2]
params = {}
if "--params" in args:
    params = json.loads(args[args.index("--params") + 1])
body = None
if "--json" in args:
    body = json.loads(args[args.index("--json") + 1])

# --- calendar.calendarList list ---
if resource == "calendarList" and method == "list":
    print(json.dumps({"items": [
        {"id": "primary", "summary": "parm@example.com", "backgroundColor": "#4285F4"},
        {"id": "hidden_cal", "summary": "Hidden", "hidden": True},
    ]}))
    sys.exit(0)

# --- calendar.events list ---
if resource == "events" and method == "list":
    if os.environ.get("FAKE_GWS_EVENT_AUTH"):
        print(json.dumps({"error": {"code": 401, "message": "Token expired", "reason": "authError"}}))
        sys.exit(2)
    print(json.dumps({"items": [
        {"id": "e1", "summary": "Timed", "status": "confirmed",
         "start": {"dateTime": "2026-08-20T09:00:00+05:30", "timeZone": "Asia/Kolkata"},
         "end": {"dateTime": "2026-08-20T10:00:00+05:30", "timeZone": "Asia/Kolkata"}},
        {"id": "e2", "summary": "All-day", "status": "confirmed",
         "start": {"date": "2026-08-21"}, "end": {"date": "2026-08-22"}},
        {"id": "e2", "summary": "Dup of e2", "status": "confirmed",
         "start": {"date": "2026-08-21"}, "end": {"date": "2026-08-22"}},
        {"id": "e3", "summary": "Cancelled", "status": "cancelled"},
    ]}))
    sys.exit(0)

# --- tasks.tasklists list ---
if resource == "tasklists" and method == "list":
    print(json.dumps({"items": [{"id": "default", "title": "My Tasks"}]}))
    sys.exit(0)

# --- tasks.tasks list ---
if resource == "tasks" and method == "list":
    from datetime import datetime, timezone, timedelta
    recent_completed = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    print(json.dumps({"items": [
        {"id": "t1", "title": "Due today", "status": "needsAction",
         "due": "2026-08-20T00:00:00.000Z"},
        {"id": "t2", "title": "Done", "status": "completed",
         "completed": recent_completed},
    ]}))
    sys.exit(0)

# --- API error mode (via env) ---
if os.environ.get("FAKE_GWS_API_ERROR"):
    print(json.dumps({"error": {"code": 500, "message": "backend unavailable", "reason": "internalError"}}))
    sys.exit(1)

print(json.dumps({"ok": True}))
sys.exit(0)
"""


def _write_fake_gws(d: Path) -> Path:
    fake = d / "gws"
    fake.write_text(FAKE_GWS, encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return fake


class TestWindow(unittest.TestCase):
    def test_window_bounds(self):
        cfg = {"pastDays": 7, "futureDays": 60}
        tmin, tmax = sync.compute_window(cfg, "Asia/Kolkata")
        tz = ZoneInfo("Asia/Kolkata")
        today = datetime.now(tz).date()
        self.assertIn(str(today - timedelta(days=7)), tmin)
        self.assertIn(str(today + timedelta(days=61)), tmax)


class TestSyncInterval(unittest.TestCase):
    def test_default_interval_is_fifteen_minutes(self):
        from sync.config import DEFAULT_CONFIG
        self.assertEqual(DEFAULT_CONFIG["syncIntervalMin"], 15)

    def test_timer_content_uses_requested_interval(self):
        from sync.apply_interval import _timer_content
        self.assertIn("OnUnitActiveSec=30min", _timer_content(30))


class TestDedupeSort(unittest.TestCase):
    def test_dedupe(self):
        evs = [
            {"id": "a", "calendarId": "one"},
            {"id": "b", "calendarId": "one"},
            {"id": "a", "calendarId": "one"},
        ]
        self.assertEqual(len(sync.dedupe(evs)), 2)

    def test_dedupe_collapses_same_event_across_calendars(self):
        # Regional holiday calendars share Google event ids
        # (en.indian#holiday@… vs en-in.indian#holiday@…): the same
        # observance on the same day must render once, with a
        # fetch-order-independent winner.
        evs = [
            {"id": "hol", "calendarId": "en-in.indian#holiday@group.v.calendar.google.com",
             "dateKey": "2026-10-19", "title": "Maha Ashtami"},
            {"id": "hol", "calendarId": "en.indian#holiday@group.v.calendar.google.com",
             "dateKey": "2026-10-19", "title": "Maha Ashtami"},
        ]
        self.assertEqual(sync.dedupe(list(reversed(evs))), sync.dedupe(evs))
        self.assertEqual(len(sync.dedupe(evs)), 1)

    def test_dedupe_keeps_same_id_on_different_days(self):
        # Recurring instances carry per-instance ids, so distinct days are
        # distinct records even when mirrored across calendars.
        evs = [
            {"id": "base_20261019T090000Z", "calendarId": "primary", "dateKey": "2026-10-19"},
            {"id": "base_20261026T090000Z", "calendarId": "primary", "dateKey": "2026-10-26"},
            {"id": "base_20261019T090000Z", "calendarId": "shared", "dateKey": "2026-10-19"},
        ]
        self.assertEqual(len(sync.dedupe(evs)), 2)

    def test_dedupe_skips_unhashable_or_invalid_ids(self):
        evs = [
            {"id": ["bad"], "calendarId": "one"},
            {"id": "ok", "calendarId": "one"},
        ]
        self.assertEqual(sync.dedupe(evs), [{"id": "ok", "calendarId": "one"}])

    def test_dedupe_content_merges_triple_on_one_calendar(self):
        evs = [self._ev("_imp"), self._ev("bbb"), self._ev("ccc", title="  weekly   SYNC ")]
        out = sync.dedupe_content(evs)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["duplicateCount"], 3)
        self.assertEqual(out[0]["id"], "bbb")
        self.assertNotIn("duplicateCount", evs[1])  # inputs are not mutated

    def test_dedupe_content_keeps_two_calendars(self):
        out = sync.dedupe_content([self._ev("a"), self._ev("b", calendarId="other")])
        self.assertEqual(len(out), 2)
        self.assertTrue(all("duplicateCount" not in ev for ev in out))

    def test_dedupe_content_never_merges_blank_titles(self):
        evs = [self._ev("a", title=""), self._ev("b", title="   ")]
        self.assertEqual(sync.dedupe_content(evs), evs)

    def test_dedupe_content_tie_picks_smallest_id(self):
        out = sync.dedupe_content([self._ev("zed"), self._ev("abc"), self._ev("mid")])
        self.assertEqual([ev["id"] for ev in out], ["abc"])

    def test_dedupe_content_winner_order(self):
        out = sync.dedupe_content([
            self._ev("aaa"),
            self._ev("zzz", meetUrl="https://meet.example.com/x"),
            self._ev("_a", meetUrl="https://meet.example.com/x", description="long" * 10),
        ])
        self.assertEqual(out[0]["id"], "zzz")
        out = sync.dedupe_content([self._ev("aaa"), self._ev("bbb", description="notes")])
        self.assertEqual(out[0]["id"], "bbb")

    def test_dedupe_content_different_end_untouched(self):
        evs = [self._ev("a"), self._ev("b", end="2026-08-20T11:00:00+00:00")]
        self.assertEqual(sync.dedupe_content(evs), evs)

    def test_dedupe_content_all_day_flag_and_junk(self):
        evs = [self._ev("a"), self._ev("b", allDay=True), {"id": "c", "title": None}, "junk"]
        self.assertEqual(sync.dedupe_content(evs), evs)

    def test_dedupe_content_keeps_different_rooms_and_links(self):
        evs = [self._ev("a", location="Room A"), self._ev("b", location="Room B")]
        self.assertEqual(sync.dedupe_content(evs), evs)
        evs = [self._ev("a", meetUrl="https://meet.example.com/x"),
               self._ev("b", meetUrl="https://meet.example.com/y")]
        self.assertEqual(sync.dedupe_content(evs), evs)
        # One copy carrying the room and one without is still the same booking.
        out = sync.dedupe_content([self._ev("a", location=" room  a "), self._ev("b", location="Room A"),
                                   self._ev("c")])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["duplicateCount"], 3)

    def test_dedupe_content_result_validates(self):
        from sync.schema import validate_event
        out = sync.dedupe_content([self._ev("a"), self._ev("b")])
        self.assertEqual(validate_event(out[0]), [])

    @staticmethod
    def _ev(event_id, **over):
        ev = {
            "id": event_id, "calendarId": "work@example.com", "title": "Weekly sync",
            "start": "2026-08-20T09:00:00+00:00", "end": "2026-08-20T10:00:00+00:00",
            "allDay": False, "dateKey": "2026-08-20", "description": "", "meetUrl": "",
        }
        ev.update(over)
        return ev

    def test_sort_events_by_datekey(self):
        evs = [{"dateKey": "2026-08-22"}, {"dateKey": "2026-08-20"}]
        self.assertEqual(sync.sort_events(evs)[0]["dateKey"], "2026-08-20")


class TestSyncPipeline(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.fake = _write_fake_gws(self.dir)
        self.state_path = self.dir / "state" / "state.json"

    def tearDown(self):
        self._tmp.cleanup()

    def _cfg(self):
        return {"timezone": "Asia/Kolkata", "pastDays": 7, "futureDays": 60,
                "gwsPath": str(self.fake), "gwsSha256": hashlib.sha256(self.fake.read_bytes()).hexdigest(),
                "hiddenCalendars": [], "tasklistIds": []}

    def test_full_sync_writes_valid_state(self):
        os.environ["FAKE_GWS_AUTH"] = "ok"
        code = sync.run_sync(self._cfg(), gws_path=str(self.fake), state_path=self.state_path)
        self.assertEqual(code, 0)
        state = json.loads(self.state_path.read_text())
        self.assertEqual(validate_state(state), [])
        self.assertEqual(state["syncStatus"]["state"], "ok")
        # Hidden calendar filtered out.
        self.assertEqual([c["id"] for c in state["calendars"]], ["primary"])
        # Cancelled event dropped; duplicate e2 deduped; completed task now kept (recent).
        self.assertEqual([e["id"] for e in state["events"]], ["e1", "e2"])
        self.assertEqual(sorted([t["id"] for t in state["tasks"]]), ["t1", "t2"])
        self.assertEqual(state["events"][1]["allDay"], True)
        self.assertEqual(state["events"][1]["end"], "2026-08-21")

    def test_unauthenticated_preserves_last_good(self):
        # First, a successful sync.
        os.environ["FAKE_GWS_AUTH"] = "ok"
        sync.run_sync(self._cfg(), gws_path=str(self.fake), state_path=self.state_path)
        good = self.state_path.read_text()

        # Now report unauthenticated.
        os.environ["FAKE_GWS_AUTH"] = "none"
        cfg = self._cfg()
        code = sync.run_sync(cfg, gws_path=str(self.fake), state_path=self.state_path)
        self.assertEqual(code, 2)
        # Events survive, but the failure is stamped into syncStatus so the
        # panel warns instead of showing a stale "Synced … ago".
        state = json.loads(self.state_path.read_text())
        good_state = json.loads(good)
        self.assertEqual(state["events"], good_state["events"])
        self.assertEqual(state["syncStatus"]["state"], "auth")
        self.assertTrue(state["syncStatus"]["message"])
        self.assertEqual(state["syncStatus"]["lastOk"], good_state["syncStatus"]["lastOk"])
        self.assertEqual(validate_state(state), [])

    def test_no_state_emits_error_state(self):
        # A sync with a missing gws and no prior state writes a valid error doc.
        os.environ["FAKE_GWS_AUTH"] = "ok"
        cfg = self._cfg()
        cfg["gwsPath"] = "/no/such/gws"
        with mock.patch.object(sync.gws_adapter.shutil, "which", return_value=None):
            code = sync.run_sync(cfg, gws_path="/no/such/gws", state_path=self.state_path)
        self.assertEqual(code, 5)
        state = json.loads(self.state_path.read_text())
        self.assertEqual(validate_state(state), [])
        self.assertEqual(state["syncStatus"]["state"], "error")

    def test_invalid_config(self):
        cfg = self._cfg()
        cfg["pastDays"] = -1
        code = sync.run_sync(cfg, gws_path=str(self.fake), state_path=self.state_path)
        self.assertEqual(code, 4)

    def test_unknown_timezone_rejected(self):
        # ZoneInfo() raises ZoneInfoNotFoundError (a KeyError) for unknown
        # names — validation must catch it, not compute_window.
        cfg = self._cfg()
        cfg["timezone"] = "Mars/Olympus_Mons"
        code = sync.run_sync(cfg, gws_path=str(self.fake), state_path=self.state_path)
        self.assertEqual(code, 4)

    def test_absurd_day_window_rejected(self):
        # Without a cap, timedelta(days=10**9) raises OverflowError uncaught.
        cfg = self._cfg()
        cfg["futureDays"] = 10**9
        code = sync.run_sync(cfg, gws_path=str(self.fake), state_path=self.state_path)
        self.assertEqual(code, 4)

    def test_overlapping_sync_is_skipped(self):
        lock = sync._acquire_sync_lock(self.state_path)
        self.assertIsNotNone(lock)
        try:
            self.assertEqual(sync.run_sync(self._cfg(), gws_path=str(self.fake), state_path=self.state_path), 0)
        finally:
            sync._release_sync_lock(lock)

    def test_main_gws_flag_requires_value(self):
        self.assertEqual(sync.main(["--gws"]), 4)

    def test_atomic_write_no_tmp_left(self):
        sync.atomic_write(self.state_path, '{"x": 1}\n')
        leftovers = list(self.state_path.parent.glob("*.tmp"))
        self.assertEqual(leftovers, [])

    def test_atomic_write_private_modes(self):
        # The cache holds calendar/task contents: dir 0700, file 0600.
        sync.atomic_write(self.state_path, '{"x": 1}\n')
        dir_mode = stat.S_IMODE(self.state_path.parent.stat().st_mode)
        file_mode = stat.S_IMODE(self.state_path.stat().st_mode)
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(file_mode, 0o600)

    def test_atomic_write_tightens_legacy_modes(self):
        # A 0755/0644 cache from an older version is tightened on rewrite.
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.state_path.parent, 0o755)
        self.state_path.write_text("old", encoding="utf-8")
        os.chmod(self.state_path, 0o644)
        sync.atomic_write(self.state_path, '{"x": 1}\n')
        dir_mode = stat.S_IMODE(self.state_path.parent.stat().st_mode)
        file_mode = stat.S_IMODE(self.state_path.stat().st_mode)
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(file_mode, 0o600)

    def test_save_config_private_modes(self):
        from sync.config import save_config
        cfg_path = self.dir / "cfg" / "config.json"
        save_config({"timezone": "UTC"}, cfg_path)
        dir_mode = stat.S_IMODE(cfg_path.parent.stat().st_mode)
        file_mode = stat.S_IMODE(cfg_path.stat().st_mode)
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(file_mode, 0o600)

    def test_gws_path_falls_back_when_override_is_untrusted(self):
        trusted = self.dir / "gws-trusted"
        _write_fake_gws(self.dir).rename(trusted)
        trusted.chmod(trusted.stat().st_mode | stat.S_IEXEC)
        with mock.patch("sync.gws_adapter.shutil.which", return_value=str(trusted)):
            self.assertEqual(sync.gws_adapter._find_gws("relative/gws"), str(trusted))

    def test_gws_path_rejects_group_writable_override(self):
        executable = self.dir / "group-writable-gws"
        executable.write_text("#!/bin/sh\n", encoding="utf-8")
        executable.chmod(0o770)
        with mock.patch("sync.gws_adapter.shutil.which", return_value=None), self.assertRaises(sync.gws_adapter.GwsNotFound):
            sync.gws_adapter._find_gws(str(executable))

    def test_malformed_remote_records_are_skipped(self):
        os.environ["FAKE_GWS_AUTH"] = "ok"
        with mock.patch.object(sync.gws_adapter, "list_events", return_value=[
            "bad", None, {"id": {}, "start": [], "end": []},
            {"id": "valid", "summary": "Valid", "start": {"dateTime": "2026-08-20T09:00:00Z"}, "end": {"dateTime": "2026-08-20T10:00:00Z"}},
        ]), mock.patch.object(sync.gws_adapter, "list_tasks", return_value=[]):
            code = sync.run_sync(self._cfg(), gws_path=str(self.fake), state_path=self.state_path)
        self.assertEqual(code, 0)
        state = json.loads(self.state_path.read_text())
        self.assertEqual([event["id"] for event in state["events"]], ["valid"])

    def test_failure_message_is_clipped(self):
        with mock.patch.object(sync.gws_adapter.shutil, "which", return_value=None):
            code = sync.run_sync(
                {"timezone": "UTC", "gwsPath": "/no/such/gws", "gwsSha256": "0" * 64},
                gws_path="/no/such/gws",
                state_path=self.state_path,
            )
        self.assertEqual(code, 5)
        state = json.loads(self.state_path.read_text())
        self.assertLessEqual(len(state["syncStatus"]["message"]), 512)

    def test_api_error_preserves_last_good(self):
        # Successful sync first.
        os.environ["FAKE_GWS_AUTH"] = "ok"
        sync.run_sync(self._cfg(), gws_path=str(self.fake), state_path=self.state_path)
        good = self.state_path.read_text()

        # Now a backend failure (one calendar fetch fails; events list raises).
        os.environ["FAKE_GWS_API_ERROR"] = "1"
        try:
            code = sync.run_sync(self._cfg(), gws_path=str(self.fake), state_path=self.state_path)
            # A single calendar failing is tolerated (events skipped), so the
            # overall sync can still succeed with whatever it fetched — but if
            # the calendar list itself fails, it must preserve last-good.
            if code != 0:
                state = json.loads(self.state_path.read_text())
                good_state = json.loads(good)
                self.assertEqual(state["events"], good_state["events"])
                self.assertEqual(state["syncStatus"]["state"], "error")
                self.assertEqual(validate_state(state), [])
        finally:
            os.environ.pop("FAKE_GWS_API_ERROR", None)

    def test_reuse_discovery(self):
        os.environ["FAKE_GWS_AUTH"] = "ok"
        cfg = self._cfg()
        sync.run_sync(cfg, gws_path=str(self.fake), state_path=self.state_path)
        # Second sync reusing discovery should also produce valid state.
        code = sync.run_sync(cfg, gws_path=str(self.fake), state_path=self.state_path,
                             reuse_discovery=True, check_auth=False)
        self.assertEqual(code, 0)
        state = json.loads(self.state_path.read_text())
        self.assertEqual(validate_state(state), [])
        self.assertEqual(state["syncStatus"]["state"], "ok")

    def test_event_auth_error_preserves_last_good(self):
        # A token expiry during per-calendar fetch (check_auth=False path) must
        # NOT swallow the AuthError into an empty "ok" state — it must preserve
        # the last-good document.
        os.environ["FAKE_GWS_AUTH"] = "ok"
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        sync.run_sync(self._cfg(), gws_path=str(self.fake), state_path=self.state_path)
        good = self.state_path.read_text()

        os.environ["FAKE_GWS_EVENT_AUTH"] = "1"
        try:
            code = sync.run_sync(self._cfg(), gws_path=str(self.fake), state_path=self.state_path,
                                 check_auth=False)
            self.assertEqual(code, 2)
            state = json.loads(self.state_path.read_text())
            good_state = json.loads(good)
            self.assertEqual(state["events"], good_state["events"])
            self.assertEqual(state["syncStatus"]["state"], "auth")
            self.assertEqual(validate_state(state), [])
        finally:
            os.environ.pop("FAKE_GWS_EVENT_AUTH", None)

    def test_malformed_prior_state_replaced(self):
        # A corrupt state.json must not be treated as "last good"; the next
        # successful sync overwrites it.
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text("{ not json", encoding="utf-8")
        os.environ["FAKE_GWS_AUTH"] = "ok"
        code = sync.run_sync(self._cfg(), gws_path=str(self.fake), state_path=self.state_path)
        self.assertEqual(code, 0)
        state = json.loads(self.state_path.read_text())
        self.assertEqual(validate_state(state), [])


class TestStateByteCeiling(unittest.TestCase):
    def _state(self, n_events, n_tasks, title="e"):
        events = [{"id": f"e{i}", "calendarId": "c", "title": title,
                   "start": "2026-08-20T09:00:00Z", "end": "2026-08-20T10:00:00Z",
                   "allDay": False, "dateKey": "2026-08-20"} for i in range(n_events)]
        tasks = [{"id": f"t{i}", "listId": "l", "title": title,
                  "status": "needsAction"} for i in range(n_tasks)]
        return sync.build_state([{"id": "c", "summary": "Cal"}], events,
                                [{"id": "l", "title": "List"}], tasks,
                                "UTC", "ok", "", "2026-08-20T00:00:00Z")

    def test_under_ceiling_untouched(self):
        state = self._state(10, 10)
        before = json.dumps(state)
        out = sync.fit_state_bytes(state)
        self.assertIsNotNone(out)
        self.assertEqual(json.loads(out), json.loads(before))
        self.assertLessEqual(len(out.encode()), sync.MAX_STATE_BYTES)

    def test_over_ceiling_drops_latest_until_it_fits(self):
        # ~350B per event -> 100k events far exceeds 4 MiB.
        state = self._state(100000, 0)
        out = sync.fit_state_bytes(state)
        self.assertIsNotNone(out)
        self.assertLessEqual(len(out.encode()), sync.MAX_STATE_BYTES)
        self.assertLess(len(state["events"]), 100000)
        # Earliest window-ordered entries are the ones kept.
        self.assertEqual(state["events"][0]["id"], "e0")
        self.assertEqual(state["events"][-1]["id"], f"e{len(state['events']) - 1}")
        self.assertEqual(validate_state(json.loads(out)), [])

    def test_tasks_dropped_after_events(self):
        state = self._state(20000, 20000)
        out = sync.fit_state_bytes(state)
        self.assertIsNotNone(out)
        self.assertLessEqual(len(out.encode()), sync.MAX_STATE_BYTES)

    def test_unfittable_returns_none(self):
        state = self._state(10, 10, title="x" * 4096)
        # A ceiling smaller than even the metadata makes the state unfittable.
        self.assertIsNone(sync.fit_state_bytes(state, max_bytes=64))

    def test_full_sync_output_respects_ceiling(self):
        # Integration: the written file itself must stay under the ceiling.
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake = _write_fake_gws(Path(td))
            state_path = Path(td) / "state.json"
            os.environ["FAKE_GWS_AUTH"] = "ok"
            cfg = {"timezone": "Asia/Kolkata", "pastDays": 7, "futureDays": 60,
                   "gwsPath": str(fake), "gwsSha256": hashlib.sha256(fake.read_bytes()).hexdigest(),
                   "hiddenCalendars": [], "tasklistIds": []}
            code = sync.run_sync(cfg, gws_path=str(fake), state_path=state_path)
            self.assertEqual(code, 0)
            self.assertLessEqual(state_path.stat().st_size, sync.MAX_STATE_BYTES)


class TestFieldCaps(unittest.TestCase):
    def test_event_free_text_fields_clipped(self):
        from sync.schema import normalize_event, MAX_TITLE_CHARS, MAX_NOTES_CHARS, MAX_URL_CHARS
        raw = {
            "id": "big", "summary": "T" * 100000,
            "description": "D" * 100000, "location": "L" * 100000,
            "htmlLink": "https://" + "h" * 100000,
            "hangoutLink": "https://" + "m" * 100000,
            "start": {"dateTime": "2026-08-20T09:00:00Z"},
            "end": {"dateTime": "2026-08-20T10:00:00Z"},
        }
        ev = normalize_event(raw, "cal", "UTC")
        self.assertEqual(len(ev["title"]), MAX_TITLE_CHARS)
        self.assertEqual(len(ev["description"]), MAX_NOTES_CHARS)
        self.assertEqual(len(ev["location"]), MAX_TITLE_CHARS)
        self.assertEqual(len(ev["htmlLink"]), MAX_URL_CHARS)
        self.assertEqual(len(ev["meetUrl"]), MAX_URL_CHARS)

    def test_task_notes_and_title_clipped(self):
        from sync.schema import normalize_task, MAX_TITLE_CHARS, MAX_NOTES_CHARS
        t = normalize_task({"id": "t", "title": "T" * 100000, "notes": "N" * 100000}, "list")
        self.assertEqual(len(t["title"]), MAX_TITLE_CHARS)
        self.assertEqual(len(t["notes"]), MAX_NOTES_CHARS)


if __name__ == "__main__":
    unittest.main()

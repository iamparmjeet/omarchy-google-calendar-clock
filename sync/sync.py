"""Sync engine for parm.clock — fetch Google Calendar + Tasks and atomically
write ``~/.local/state/parm.clock/state.json``.

Pipeline:

    load+validate config
    -> verify gws exists
    -> auth check (gws auth status)
    -> calendarList.list -> filter calendars
    -> tasklists.list
    -> window (pastDays / futureDays)
    -> events.list per calendar (singleEvents=true, orderBy=startTime)
    -> tasks.list per list (due window)
    -> normalize -> dedupe -> dedupe_content -> sort -> validate
    -> merge syncStatus
    -> atomic write (tmp -> fsync -> rename)

Exit codes: 0 ok, 2 auth, 3 api, 4 config, 5 io. On any failure a previously
valid ``state.json`` is preserved.
"""

from __future__ import annotations

import json
import os
import sys
import fcntl
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from itertools import count
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Unique-per-process counter for atomic_write temp names (see atomic_write).
_TMP_COUNTER = count()

# Aggregate caps for state.json: even across many calendars/tasklists the
# document stays bounded; overflow keeps the earliest window-ordered entries.
MAX_STATE_EVENTS = 10000
MAX_STATE_TASKS = 10000
MAX_CALENDARS = 100
MAX_TASKLISTS = 100
MAX_FETCH_SOURCES = 100

# Hard ceiling on the serialized state.json. Field caps bound each record and
# the item caps bound record counts, but together they still only bound the
# document asymptotically — this byte ceiling is the guarantee the QML reader
# relies on (Model.js refuses anything larger), so the writer must never emit
# a document past it. Overflow drops the latest window-ordered entries first.
MAX_STATE_BYTES = 4 * 1024 * 1024

# Allow running both as ``python3 sync/sync.py`` (systemd) and as a package
# module (``python3 -m sync.sync`` or tests importing ``sync.sync``).
if __package__ in (None, ""):
    _ROOT = Path(__file__).resolve().parent.parent
    if str(_ROOT) not in sys.path:
        sys.path.insert(0, str(_ROOT))
    from sync import gws_adapter
    from sync.config import DEFAULT_CONFIG, load_config, validate_config
    from sync.schema import clip, empty_state, normalize_event, normalize_task, utc_now, validate_state, valid_id
else:
    from . import gws_adapter
    from .config import DEFAULT_CONFIG, load_config, validate_config
    from .schema import clip, empty_state, normalize_event, normalize_task, utc_now, validate_state, valid_id
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")).expanduser() / "parm.clock"
STATE_PATH = STATE_DIR / "state.json"


def _acquire_sync_lock(target: Path):
    """Keep timer and post-mutation refreshes from running concurrently."""
    target.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(target.parent, 0o700)
    lock_path = target.with_name(".sync.lock")
    lock = lock_path.open("a+", encoding="utf-8")
    os.chmod(lock_path, 0o600)
    try:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return None
    return lock


def _release_sync_lock(lock) -> None:
    if lock is not None:
        lock.close()


def now_iso() -> str:
    return utc_now().isoformat().replace("+00:00", "Z")


def compute_window(cfg: dict, tz_name: str) -> tuple[str, str]:
    """Return (timeMin, timeMax) RFC3339 bounds for the sync window.

    timeMin is the lower bound on an event's *end*; timeMax the upper bound on
    its *start* (per the Calendar API). We widen by pastDays/futureDays from
    today, using the local timezone so the window aligns to local days.
    """
    tz = ZoneInfo(tz_name)
    today = datetime.now(tz).date()
    start = datetime.combine(today - timedelta(days=int(cfg.get("pastDays", 7))), datetime.min.time(), tzinfo=tz)
    end = datetime.combine(today + timedelta(days=int(cfg.get("futureDays", 60)) + 1), datetime.min.time(), tzinfo=tz)
    return start.isoformat(), end.isoformat()


def filter_calendars(calendars: list[dict], cfg: dict) -> list[dict]:
    """Drop calendars Google itself marks hidden.

    The plugin's own ``hiddenCalendars`` UI setting (shell.json) is applied at
    display time by the panel; it must NOT be applied here, or a hidden
    calendar vanishes from state.json and can never be re-toggled in settings.
    """
    return [cal for cal in calendars if isinstance(cal, dict) and not cal.get("hidden")]


def filter_tasklists(tasklists: list[dict], cfg: dict) -> list[dict]:
    allow = {item for item in cfg.get("tasklistIds", []) if isinstance(item, str)}
    if not allow:
        return tasklists
    return [tl for tl in tasklists if isinstance(tl, dict) and tl.get("id") in allow]


def dedupe(events: list[dict]) -> list[dict]:
    """Remove duplicate events, keeping one record per event instance.

    Pass 1 collapses exact (calendarId, id) repeats (e.g. overlapping fetch
    windows hitting the same calendar twice). Pass 2 collapses the same
    Google event surfacing from several subscribed calendars: regional
    holiday calendars (``en.indian#holiday@…`` vs ``en-in.indian#holiday@…``)
    share event ids, so every observance would otherwise render twice.
    Recurring instances are unaffected — each instance carries its own date.
    The winner is deterministic (smallest calendarId), independent of fetch
    order.
    """
    seen: set[tuple[str, str]] = set()
    unique: list[dict] = []
    for ev in events:
        event_id = ev.get("id")
        calendar_id = ev.get("calendarId")
        if not isinstance(event_id, str) or not event_id or not isinstance(calendar_id, str):
            continue
        key = (calendar_id, event_id)
        if key in seen:
            continue
        seen.add(key)
        unique.append(ev)
    winner_index: dict[tuple[str, str], int] = {}
    out: list[dict] = []
    for ev in unique:
        date_key = ev.get("dateKey")
        key = (ev["id"], date_key if isinstance(date_key, str) else "")
        if key in winner_index:
            idx = winner_index[key]
            if str(ev.get("calendarId") or "") < str(out[idx].get("calendarId") or ""):
                out[idx] = ev
            continue
        winner_index[key] = len(out)
        out.append(ev)
    return out


def _content_key(ev: dict):
    """Merge key for content-identical events, or None when it must not merge."""
    title = ev.get("title")
    start, end = ev.get("start"), ev.get("end")
    calendar_id = ev.get("calendarId")
    if not all(isinstance(v, str) for v in (title, start, end, calendar_id)):
        return None
    folded = " ".join(title.split()).casefold()
    if not folded or not start:
        return None
    return (calendar_id, bool(ev.get("allDay")), start, end, folded)


def _winner_rank(ev: dict):
    event_id = ev.get("id") if isinstance(ev.get("id"), str) else ""
    description = ev.get("description") if isinstance(ev.get("description"), str) else ""
    return (
        event_id.startswith("_"),      # native ids before imported "_" ids
        not ev.get("meetUrl"),         # then one that carries a meeting link
        -len(description),             # then the fullest description
        event_id,                      # then smallest id, so the pick is stable
    )


def _distinct_places(group: list[dict]) -> bool:
    """True when the group names two different rooms or two different links."""
    for field in ("location", "meetUrl"):
        seen = {
            " ".join(ev[field].split()).casefold()
            for ev in group
            if isinstance(ev.get(field), str) and ev[field].strip()
        }
        if len(seen) > 1:
            return True
    return False


def dedupe_content(events: list[dict]) -> list[dict]:
    """Merge same-calendar events that differ only by id.

    An import, a Gmail-created event and an invitation can land as three
    separate Google events with identical calendar, times and title. They are
    collapsed to one deterministic winner, which gains ``duplicateCount``.
    Events on different calendars, with different times, or with a blank
    title are never merged; nor is a group that names two different locations
    or meeting links, which is two real bookings rather than one echoed.
    """
    groups: dict = {}
    order: list = []
    for index, ev in enumerate(events):
        key = _content_key(ev) if isinstance(ev, dict) else None
        if key is None:
            key = ("__unique__", index)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(ev)
    out: list[dict] = []
    for key in order:
        group = groups[key]
        if len(group) == 1 or _distinct_places(group):
            out.extend(group)
            continue
        winner = dict(min(group, key=_winner_rank))
        winner["duplicateCount"] = len(group)
        out.append(winner)
    return out


def sort_events(events: list[dict]) -> list[dict]:
    def key(ev: dict):
        return (ev.get("dateKey") or "", ev.get("start") or "")
    return sorted(events, key=key)


def sort_tasks(tasks: list[dict]) -> list[dict]:
    def key(t: dict):
        return (t.get("due") or "9999-99-99", t.get("title") or "")
    return sorted(tasks, key=key)


def _cap(items: list[dict], limit: int, what: str) -> list[dict]:
    """Bound an aggregate list, keeping the earliest (already sorted) entries."""
    if len(items) <= limit:
        return items
    print(f"warning: {len(items)} {what} exceeded cap {limit}; keeping earliest {limit}", file=sys.stderr)
    return items[:limit]


def _serialize_state(state: dict) -> str:
    return json.dumps(state, indent=2, ensure_ascii=False) + "\n"


def fit_state_bytes(state: dict, max_bytes: int = MAX_STATE_BYTES) -> Optional[str]:
    """Serialize ``state``, dropping latest window-ordered entries until the
    document fits ``max_bytes``.

    Returns the serialized document, or ``None`` if it cannot fit even with
    both lists empty (only possible with a caller-built state whose metadata
    alone exceeds the ceiling — never the case for states built here, since
    field caps bound every metadata string).
    """
    serialized = _serialize_state(state)
    if len(serialized.encode("utf-8")) <= max_bytes:
        return serialized
    dropped = 0
    while state["events"] or state["tasks"]:
        if state["tasks"]:
            state["tasks"].pop()
        else:
            state["events"].pop()
        dropped += 1
        # Re-serialize only every 256 drops: fitting is not exact-fit, it just
        # needs to land under the ceiling, and serializing per-drop on a
        # 10k-item list is O(n^2) in the worst case.
        if dropped % 256 == 0 or not (state["events"] or state["tasks"]):
            serialized = _serialize_state(state)
            if len(serialized.encode("utf-8")) <= max_bytes:
                if dropped:
                    print(f"warning: state.json exceeded {max_bytes} bytes; dropped {dropped} latest entries", file=sys.stderr)
                return serialized
    return None


def atomic_write(path: Path, data: str) -> None:
    """Write ``data`` to ``path`` atomically (tmp -> fsync -> rename).

    The cache holds calendar/task contents, so the directory is kept 0700 and
    the file 0600 — other local accounts must not be able to read it. Modes
    are re-asserted on every write, so a 0755/0644 cache left by an older
    version is tightened on the first sync after upgrade.

    The temp file is unique per writer (pid + counter) so that two concurrent
    syncs — e.g. the systemd timer firing while a post-write refresh is still
    writing — never share a tmp path and interleave into a corrupt rename.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{next(_TMP_COUNTER)}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        # fchmod re-asserts 0600 even if a stale tmp (0644) already existed.
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def load_last_good(target: Optional[Path] = None) -> Optional[dict]:
    """Return the current state.json if it validates, else None."""
    path = target or STATE_PATH
    try:
        # Bounded single-open read: state.json is user-writable, so it can be
        # replaced by something arbitrarily large. Never materialize more than
        # the writer's own ceiling (MAX_STATE_BYTES); a larger file is foreign
        # or corrupt and gets no last-good treatment.
        with path.open("rb") as f:
            raw_bytes = f.read(MAX_STATE_BYTES + 1)
        if len(raw_bytes) > MAX_STATE_BYTES:
            return None
        state = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, ValueError):
        return None
    if validate_state(state):
        return None
    return state


def build_state(
    calendars: list[dict],
    events: list[dict],
    tasklists: list[dict],
    tasks: list[dict],
    timezone: str,
    sync_state: str,
    message: str,
    last_ok: Optional[str],
) -> dict:
    return {
        "version": 1,
        "syncedAt": now_iso(),
        "source": "google",
        "timezone": timezone,
        "calendars": [
            {
                "id": c.get("id", ""),
                "name": (c.get("summary") or c.get("summaryOverride") or c.get("name") or c.get("id", ""))[:512],
                "color": (c.get("backgroundColor") or c.get("color") or "")[:32],
                "visible": True,
                "primary": bool(c.get("primary")),
            }
            for c in calendars
        ],
        "events": events,
        "tasklists": [{"id": t.get("id", ""), "title": (t.get("title") or "")[:512]} for t in tasklists],
        "tasks": tasks,
        "syncStatus": {"state": sync_state, "message": message, "lastOk": last_ok},
    }


def run_sync(
    cfg: Optional[dict] = None,
    *,
    gws_path: Optional[str] = None,
    state_path: Optional[Path] = None,
    fetch: bool = True,
    check_auth: bool = True,
    reuse_discovery: bool = False,
) -> int:
    """Run one full sync. Returns a process exit code.

    ``fetch=False`` performs validation + atomic write of an empty state only
    (used in tests and pre-auth bootstrap). ``check_auth=False`` skips the
    explicit ``gws auth status`` probe (which costs ~3s decrypting the keyring);
    real API calls still fail with an AuthError if the token is invalid.
    ``reuse_discovery=True`` skips calendar/tasklist discovery and reuses the
    lists from the last-good state (fast post-write refresh).
    """
    target = state_path or STATE_PATH
    lock = _acquire_sync_lock(target)
    if lock is None:
        print("sync already running; skipping overlapping invocation", file=sys.stderr)
        return 0

    if cfg is None:
        cfg = load_config()
    else:
        # Merge over defaults so partial configs (e.g. from tests) validate.
        cfg = {**DEFAULT_CONFIG, **cfg}

    config_errors = validate_config(cfg)
    if config_errors:
        _preserve_or_emit_failure(target, cfg, "error", "; ".join(config_errors))
        _release_sync_lock(lock)
        return 4

    timezone = cfg.get("timezone") or DEFAULT_CONFIG["timezone"]

    # Locate gws.
    try:
        exe = gws_adapter._find_gws(gws_path or cfg.get("gwsPath"), cfg.get("gwsSha256") or None)
    except gws_adapter.GwsNotFound as e:
        _preserve_or_emit_failure(target, cfg, "error", str(e))
        _release_sync_lock(lock)
        return 5

    if not fetch:
        try:
            state = empty_state(timezone, "never", "not yet synced")
            atomic_write(target, json.dumps(state, indent=2, ensure_ascii=False) + "\n")
            return 0
        finally:
            _release_sync_lock(lock)

    try:
        # Auth check: any auth failure raises AuthError and we stop.
        if check_auth:
            auth = gws_adapter.auth_status(exe, cfg.get("gwsSha256") or None)
            if auth.get("auth_method") in (None, "none"):
                raise gws_adapter.AuthError("not authenticated — run `gws auth login`")

        if reuse_discovery:
            prior = load_last_good(target)
            if prior is None:
                # No prior state to lean on — fall back to full discovery.
                reuse_discovery = False
            else:
                calendars = prior.get("calendars", [])
                tasklists = prior.get("tasklists", [])

        if not reuse_discovery:
            raw_calendars = gws_adapter.list_calendars(exe, cfg.get("gwsSha256") or None)
            calendars = filter_calendars(raw_calendars, cfg)
            raw_tasklists = gws_adapter.list_tasklists(exe, cfg.get("gwsSha256") or None)
            tasklists = filter_tasklists(raw_tasklists, cfg)

        calendars = [c for c in calendars if isinstance(c, dict) and valid_id(c.get("id"))]
        tasklists = [t for t in tasklists if isinstance(t, dict) and valid_id(t.get("id"))]
        if len(calendars) > MAX_CALENDARS:
            print(f"warning: limiting calendars to {MAX_CALENDARS}", file=sys.stderr)
            calendars = calendars[:MAX_CALENDARS]
        if len(tasklists) > MAX_TASKLISTS:
            print(f"warning: limiting tasklists to {MAX_TASKLISTS}", file=sys.stderr)
            tasklists = tasklists[:MAX_TASKLISTS]
        if len(calendars) + len(tasklists) > MAX_FETCH_SOURCES:
            remaining = max(0, MAX_FETCH_SOURCES - len(calendars))
            if len(calendars) > MAX_FETCH_SOURCES:
                calendars = calendars[:MAX_FETCH_SOURCES]
                tasklists = []
            else:
                tasklists = tasklists[:remaining]
            print(f"warning: limiting calendar/task fetches to {MAX_FETCH_SOURCES}", file=sys.stderr)
        calendar_ids = [c["id"] for c in calendars]

        time_min, time_max = compute_window(cfg, timezone)

        events: list[dict] = []

        def _fetch_events(cal_id: str) -> list[dict]:
            out: list[dict] = []
            try:
                for raw in gws_adapter.list_events(
                    cal_id, time_min, time_max, gws_path=exe,
                    expected_sha256=cfg.get("gwsSha256") or None,
                ):
                    if not isinstance(raw, dict):
                        print(f"warning: calendar {cal_id} returned a non-object event; skipped", file=sys.stderr)
                        continue
                    if raw.get("status") == "cancelled":
                        continue
                    normalized = normalize_event(raw, cal_id, timezone)
                    if valid_id(normalized.get("id")):
                        out.append(normalized)
                    else:
                        print(f"warning: calendar {cal_id} returned an event without a string id; skipped", file=sys.stderr)
            except (gws_adapter.AuthError, gws_adapter.ApiError):
                # Auth/API failures must NOT be swallowed: swallowing them here
                # would let an expired token (check_auth=False refresh) write an
                # empty "ok" state over the last-good state. Re-raise so the
                # outer handler preserves last-good.
                raise
            except gws_adapter.GwsError as e:
                # One calendar failing transiently (timeout, discovery, or a
                # response over the adapter's byte/page/item caps) should not
                # abort the whole sync; that calendar is skipped, with a
                # stderr note for the journal.
                print(f"warning: calendar {cal_id} skipped: {e}", file=sys.stderr)
            return out

        def _fetch_tasks(tl_id: str) -> list[dict]:
            out: list[dict] = []
            try:
                for raw in gws_adapter.list_tasks(
                    tl_id, due_max=time_max, show_completed=True, gws_path=exe,
                    expected_sha256=cfg.get("gwsSha256") or None,
                ):
                    if not isinstance(raw, dict):
                        print(f"warning: tasklist {tl_id} returned a non-object task; skipped", file=sys.stderr)
                        continue
                    normalized = normalize_task(raw, tl_id)
                    if not valid_id(normalized.get("id")):
                        print(f"warning: tasklist {tl_id} returned a task without a string id; skipped", file=sys.stderr)
                        continue
                    # Recent-only filter for completed tasks: keep completed only if
                    # completed within last 30 days, to avoid syncing hundreds of
                    # historical tasks while still showing recent completions mixed
                    # with open tasks. Undated completed without timestamp is kept
                    # if due is undated (user just completed it).
                    if normalized.get("status") == "completed":
                        comp = normalized.get("completed") or ""
                        if comp:
                            try:
                                from sync.schema import parse_datetime
                                dt = parse_datetime(comp)
                                if dt is not None:
                                    age_days = (utc_now() - dt).total_seconds() / 86400
                                    if age_days > 30:
                                        continue
                            except Exception:
                                pass
                    out.append(normalized)
            except (gws_adapter.AuthError, gws_adapter.ApiError):
                raise
            except gws_adapter.GwsError as e:
                print(f"warning: tasklist {tl_id} skipped: {e}", file=sys.stderr)
            return out

        pool = ThreadPoolExecutor(max_workers=6)
        try:
            event_futures = {pool.submit(_fetch_events, c): "event" for c in calendar_ids}
            task_futures = {pool.submit(_fetch_tasks, t["id"]): "task" for t in tasklists}

            events = []
            tasks = []
            for fut in as_completed(list(event_futures) + list(task_futures)):
                kind = event_futures.get(fut) or task_futures.get(fut)
                if kind == "event":
                    events.extend(fut.result())
                else:
                    tasks.extend(fut.result())
        except BaseException:
            # An auth/api failure from any worker must not wait out the still
            # queued fetches (each gws call can take up to its 120s timeout):
            # cancel the queue, leave the in-flight calls, and re-raise.
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            pool.shutdown(wait=True)

        events = _cap(sort_events(dedupe_content(dedupe(events))), MAX_STATE_EVENTS, "events")
        tasks = _cap(sort_tasks(tasks), MAX_STATE_TASKS, "tasks")

        state = build_state(
            calendars, events, tasklists, tasks,
            timezone, "ok", "", now_iso(),
        )

        errors = validate_state(state)
        if errors:
            # Do NOT overwrite good state with an invalid document.
            _preserve_or_emit_failure(target, cfg, "error", "invalid state: " + "; ".join(errors))
            return 3

        serialized = fit_state_bytes(state)
        if serialized is None:
            _preserve_or_emit_failure(target, cfg, "error", f"state cannot fit under {MAX_STATE_BYTES} bytes")
            return 3

        atomic_write(target, serialized)
        return 0

    except gws_adapter.AuthError as e:
        _preserve_or_emit_failure(target, cfg, "auth", str(e))
        return 2
    except gws_adapter.ApiError as e:
        _preserve_or_emit_failure(target, cfg, "error", str(e))
        return 3
    except gws_adapter.GwsNotFound as e:
        # Must precede the GwsError clause: GwsNotFound subclasses GwsError,
        # and a missing binary raised inside this try must map to exit 5.
        _preserve_or_emit_failure(target, cfg, "error", str(e))
        return 5
    except gws_adapter.GwsError as e:
        # Validation/discovery/timeout/internal/limit gws failures. Not auth
        # and not a Google API rejection, but still not success — preserve
        # last-good.
        _preserve_or_emit_failure(target, cfg, "error", str(e))
        return 3
    except ZoneInfoNotFoundError:
        # Defense in depth: validate_config rejects unknown zones, but a
        # caller-provided cfg must still fail as a clean config error rather
        # than an uncaught KeyError from compute_window.
        _preserve_or_emit_failure(target, cfg, "error", f"unknown timezone: {timezone}")
        return 4
    except OSError as e:
        _preserve_or_emit_failure(target, cfg, "error", f"io error: {e}")
        return 5
    finally:
        _release_sync_lock(lock)


def _preserve_or_emit_failure(target: Path, cfg: dict, sync_state: str, message: str) -> None:
    """Keep last-good events usable but stamp the failure into its syncStatus.

    The cached events/calendars/tasks stay intact (the panel keeps working
    offline and is never stuck), while syncStatus tells the truth about the
    latest attempt — so the panel footer warns (e.g. auth expired, with the
    re-login command) instead of showing a stale "Synced … ago" with no hint
    of what broke. With no prior good state, emit a valid empty document
    marked with the failure, so the UI still has something to render.
    """
    prior = load_last_good(target)
    if prior is not None:
        prior["syncStatus"] = {
            "state": sync_state,
            "message": clip(message, 512),
            # Untouched: still the last SUCCESSFUL sync, which is what the
            # panel's staleness math is relative to.
            "lastOk": (prior.get("syncStatus") or {}).get("lastOk"),
        }
        serialized = _serialize_state(prior)
        # The message swap can add at most ~512 bytes; shrink it rather than
        # ever emitting a document past the ceiling the QML reader enforces
        # (an over-ceiling file would blank the panel entirely).
        while len(serialized.encode("utf-8")) > MAX_STATE_BYTES and prior["syncStatus"]["message"]:
            prior["syncStatus"]["message"] = prior["syncStatus"]["message"][: len(prior["syncStatus"]["message"]) // 2]
            serialized = _serialize_state(prior)
        if validate_state(prior) or len(serialized.encode("utf-8")) > MAX_STATE_BYTES:
            # Should not happen (only syncStatus changed, within schema), but
            # never replace good data with an invalid document.
            print(f"sync failed ({sync_state}): {clip(message, 512)}", file=sys.stderr)
            return
        try:
            atomic_write(target, serialized)
        except OSError:
            pass
        print(f"sync failed ({sync_state}): {clip(message, 512)}", file=sys.stderr)
        return
    # No good state yet — emit a valid empty document marked with the failure,
    # so the UI still has something schema-valid to render.
    state = empty_state(
        cfg.get("timezone") or DEFAULT_CONFIG["timezone"],
        sync_state,
        clip(message, 512),
    )
    try:
        atomic_write(target, json.dumps(state, indent=2, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main(argv: Optional[list[str]] = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    gws_path = None
    if "--gws" in args:
        i = args.index("--gws")
        if i + 1 >= len(args):
            print("error: --gws requires a value", file=sys.stderr)
            return 4
        gws_path = args[i + 1]
    return run_sync(gws_path=gws_path)


if __name__ == "__main__":
    sys.exit(main())

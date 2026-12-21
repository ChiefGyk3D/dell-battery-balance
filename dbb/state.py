#
# dell-battery-balance - wear tracking and charge-ceiling balancing for the
# two battery packs in a Dell Latitude Rugged.
#
# Copyright (C) 2026 ChiefGyk3D
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. See the LICENSE file for the full text.
#
"""Persistent counters and sample log, stored under STATE_DIR."""

import csv
import fcntl
import json
import os
import re
import stat
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from dbb.io import (
    MAX_STATE_BYTES,
    UnsafeFileError,
    atomic_write_bytes,
    atomic_write_text,
    read_regular_file,
    sanitize_control,
)
from dbb.sysfs import BATS

STATE_DIR = Path(os.environ.get("DBB_STATE_DIR", "/var/lib/dell-battery-balance"))
STATE_FILE = STATE_DIR / "state.json"
STATE_LOCK_TIMEOUT_S = 30.0
STATE_LOCK_POLL_S = 0.05

CSV_FIELDS = [
    "ts",
    "boot_id",
    "ac_online",
    "bat",
    "status",
    "capacity",
    "charge_now_uah",
    "charge_full_uah",
    "voltage_now_uv",
    "current_now_ua",
    "temp_dc",
]


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_state():
    return {
        "version": 2,
        "created": now_iso(),
        "packs": {},
        "tenures": [],
        "slots": {b: None for b in BATS},
        "pending": {},
        "next_tenure_id": 1,
        "next_event_id": 1,
        "last": None,
        "discharge_first": {b: 0 for b in BATS},
        "sessions": 0,
        "policy": None,
        "ac_run_start_ts": None,
        "profile_switched_ts": None,
        "one_off_revert_hours": None,
        "battery_run_start_ts": None,
        "last_battery_stint_end_ts": None,
        "revert_warned_ts": None,
        "firmware": {},
        "events": [],
        "absent_since_ts": None,
        "absent_samples": 0,
        "identity": {"slots": {}, "twin_samples": 0},
        "config_error": None,
        "config_snapshot": None,
    }


def add_event(state, kind, detail):
    # Ids are monotonic and never reused, so the applet can notify once per
    # event with a single high-water mark even after the list is trimmed.
    eid = state.get("next_event_id", 1)
    state.setdefault("events", []).append(
        {
            "id": eid,
            "ts": now_iso(),
            "kind": sanitize_control(kind),
            "detail": sanitize_control(detail),
        }
    )
    state["next_event_id"] = eid + 1
    del state["events"][:-500]


def _number_events(state):
    """Events gained ids in 0.3. Number any older ones once, in order."""
    evs = state.get("events", [])
    if any("id" not in e for e in evs):
        for i, e in enumerate(evs, 1):
            e["id"] = i
        state["next_event_id"] = len(evs) + 1


def _reject_dup_keys(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate key {k!r}")
        obj[k] = v
    return obj


def _reject_nonfinite(val):
    raise ValueError(f"non-finite number {val!r}")


def _validate_state_structure(state):
    if not isinstance(state, dict):
        raise TypeError("top level must be a JSON object")
    if "version" in state:
        ver = state["version"]
        if not isinstance(ver, int) or isinstance(ver, bool):
            raise TypeError("version must be an integer")
    if "events" in state:
        evs = state["events"]
        if not isinstance(evs, list) or not all(isinstance(e, dict) for e in evs):
            raise TypeError("events must be a list of objects")
    if "tenures" in state:
        tens = state["tenures"]
        if not isinstance(tens, list) or not all(isinstance(t, dict) for t in tens):
            raise TypeError("tenures must be a list of objects")
    for key in ("packs", "pending"):
        if key in state:
            val = state[key]
            if not isinstance(val, dict) or not all(
                isinstance(v, dict) for v in val.values()
            ):
                raise TypeError(f"{key} must be a mapping of objects")
    for key in ("slots", "firmware"):
        if key in state and not isinstance(state[key], dict):
            raise TypeError(f"{key} must be an object")
    for key in ("overnight", "identity"):
        if key in state and state[key] is not None and not isinstance(state[key], dict):
            raise TypeError(f"{key} must be an object or null")
    ov = state.get("overnight")
    if (
        isinstance(ov, dict)
        and "charge_ua" in ov
        and not isinstance(ov["charge_ua"], dict)
    ):
        raise TypeError("overnight.charge_ua must be an object")


def _parse_state_bytes(raw):
    state = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_reject_dup_keys,
        parse_constant=_reject_nonfinite,
    )
    _validate_state_structure(state)
    return state


def _parse_state_file(path):
    raw = read_regular_file(path, MAX_STATE_BYTES)
    return _parse_state_bytes(raw)


def _finalize_loaded_state(state):
    if state.get("version", 1) < 2:
        from dbb import registry  # local import: registry imports state

        state = registry.migrate_v1(state)
    base = new_state()
    for k, v in base.items():
        state.setdefault(k, v)
    _number_events(state)
    return state


def _load_and_finalize(path):
    return _finalize_loaded_state(_parse_state_file(path))


def load_state():
    bak = STATE_FILE.with_name(STATE_FILE.name + ".bak")
    try:
        return _load_and_finalize(STATE_FILE)
    except FileNotFoundError:
        return new_state()
    except PermissionError:
        if not os.access(STATE_DIR, os.R_OK | os.X_OK):
            sys.exit(
                f"error: cannot read {STATE_DIR} as this user.\n"
                f"       Fix the install with: sudo chmod 2775 {STATE_DIR}"
            )
        sys.exit(
            f"error: cannot read {STATE_FILE} as this user.\n"
            f"       Fix the install with: sudo chmod 664 {STATE_FILE}"
        )
    except (
        UnsafeFileError,
        OSError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        RecursionError,
        OverflowError,
        TypeError,
        ValueError,
    ) as e:
        if not isinstance(e, UnsafeFileError):
            try:
                recovered = _load_and_finalize(bak)
            except (
                FileNotFoundError,
                OSError,
                json.JSONDecodeError,
                UnicodeDecodeError,
                RecursionError,
                OverflowError,
                TypeError,
                ValueError,
            ):
                sys.exit(f"error: cannot read {STATE_FILE}: {e}")
            print(
                f"warning: {STATE_FILE} unreadable ({e}); recovered from {bak}",
                file=sys.stderr,
            )
            return recovered
        sys.exit(f"error: cannot read {STATE_FILE}: {e}")


@contextmanager
def state_lock(timeout=STATE_LOCK_TIMEOUT_S):
    """Exclusive lock over a load-modify-save of state.json, so the timer's
    tick, a manual `check` and a `pack ...` edit never overwrite each other.
    Opened read-only: flock does not need write access, so a lock file
    created by root with the service umask still works for the service."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = STATE_DIR / "state.lock"
    # 0664 is intended (not a leak): the lock file holds no data; group-write lets the
    # service account and a stray root run share it (see README, State).
    flags = (
        os.O_RDONLY
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(os.fspath(lock_path), flags, 0o664)
    locked = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeFileError(f"{lock_path}: not a regular file")
        try:
            os.fchmod(fd, 0o664)
        except OSError:
            pass
        deadline = time.monotonic() + float(timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"timed out after {timeout:g}s waiting for {lock_path}"
                    ) from None
                time.sleep(min(STATE_LOCK_POLL_S, remaining))
        yield
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        old_bytes = read_regular_file(STATE_FILE, MAX_STATE_BYTES)
        _parse_state_bytes(old_bytes)
    except (
        OSError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        RecursionError,
        OverflowError,
        TypeError,
        ValueError,
    ):
        old_bytes = None
    if old_bytes is not None:
        bak = STATE_FILE.with_name(STATE_FILE.name + ".bak")
        atomic_write_bytes(bak, old_bytes, 0o664)
    # The service account writes; root may too (a `sudo` run), and with the
    # state directory setgid to the service group a root-created file stays
    # group-writable, so one stray root run never locks the service account
    # out. Any user may read.
    atomic_write_text(
        STATE_FILE,
        json.dumps(state, indent=2, sort_keys=True),
        0o664,
        dir_mode=0o2775,
    )


def sample_log_path(ts):
    year = datetime.fromtimestamp(ts, timezone.utc).year
    return STATE_DIR / f"samples-{year}.csv"


SAMPLE_LOG_RE = re.compile(r"^samples-(\d{4})\.csv$")


def prune_sample_logs(now_ts, keep_years):
    """Delete per-year sample logs older than the newest `keep_years`
    calendar years (UTC), counting the current year as one. Only files
    named exactly samples-YYYY.csv are candidates; the orphaned 0.1
    samples.csv and anything else in the directory are never touched."""
    cutoff = datetime.fromtimestamp(now_ts, timezone.utc).year - int(keep_years) + 1
    try:
        names = sorted(os.listdir(STATE_DIR))
    except OSError:
        return []
    removed = []
    for name in names:
        m = SAMPLE_LOG_RE.match(name)
        if m and int(m.group(1)) < cutoff:
            try:
                os.remove(STATE_DIR / name)
                removed.append(name)
            except OSError:
                pass
    return removed


def append_log(s):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log = sample_log_path(s["ts"])
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_APPEND
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(os.fspath(log), flags, 0o664)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeFileError(f"{log}: not a regular file")
        new = st.st_size == 0
        try:
            os.fchmod(fd, 0o664)
        except OSError:
            pass
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "a", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        if new:
            w.writeheader()
        for b, v in s["bats"].items():
            w.writerow(
                {
                    "ts": f"{s['ts']:.0f}",
                    "boot_id": s["boot_id"],
                    "ac_online": s["ac_online"],
                    "bat": b,
                    "status": v["status"],
                    "capacity": v["capacity"],
                    "charge_now_uah": v["charge_now_uah"],
                    "charge_full_uah": v["charge_full_uah"],
                    "voltage_now_uv": v["voltage_now_uv"],
                    "current_now_ua": v["current_now_ua"],
                    "temp_dc": v["temp_dc"],
                }
            )
        fh.flush()
        os.fsync(fh.fileno())

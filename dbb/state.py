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
import math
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
    inherit_dir_owner_if_root,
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


def _parse_finite_float(text):
    val = float(text)
    if not math.isfinite(val):
        raise ValueError(f"non-finite float {text!r}")
    return val


def _parse_bounded_int(text):
    val = int(text)
    try:
        if not math.isfinite(val):
            raise ValueError(f"non-finite integer {text!r}")
    except OverflowError as e:
        raise ValueError(f"integer out of float range {text!r}") from e
    return val


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _is_finite_num(v):
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def _is_band(v):
    return isinstance(v, list) and len(v) == 2 and all(_is_int(x) for x in v)


def _validate_pending_entry(q, tenures_by_id, packs, *, expected_slot=None):
    if not isinstance(q, dict):
        raise TypeError("pending entries must be objects")
    if (
        not _is_int(q.get("tenure_id"))
        or not isinstance(q.get("guess"), str)
        or not isinstance(q.get("reason"), str)
        or not isinstance(q.get("opened_ts"), str)
    ):
        raise TypeError("pending entries missing required typed fields")
    if q["tenure_id"] not in tenures_by_id:
        raise ValueError(f"pending references unknown tenure {q['tenure_id']!r}")
    if (
        expected_slot is not None
        and tenures_by_id[q["tenure_id"]]["slot"] != expected_slot
    ):
        raise ValueError(
            f"pending.{expected_slot} references tenure {q['tenure_id']} "
            f"belonging to {tenures_by_id[q['tenure_id']]['slot']}"
        )
    if q.get("previous_pack") is not None:
        if not isinstance(q["previous_pack"], str):
            raise TypeError("pending previous_pack must be a string or null")
        if not isinstance(packs, dict) or q["previous_pack"] not in packs:
            raise ValueError(
                f"pending references unknown previous_pack {q['previous_pack']!r}"
            )
    if q.get("delta_pct") is not None and not _is_finite_num(q["delta_pct"]):
        raise TypeError("pending delta_pct must be a finite number or null")


def _validate_tenure_entry(t, packs):
    if not isinstance(t, dict):
        raise TypeError("tenures entries must be objects")
    if not _is_int(t.get("id")) or not isinstance(t.get("slot"), str):
        raise TypeError("tenures entries must carry integer id and string slot")
    if "pack" not in t or (t["pack"] is not None and not isinstance(t["pack"], str)):
        raise TypeError("tenures entries must carry string or null pack")
    if t["pack"] is not None and (
        not isinstance(packs, dict) or t["pack"] not in packs
    ):
        raise ValueError(f"tenure references unknown pack {t['pack']!r}")
    for nullable_num in ("start_ts", "end_ts", "design_uah"):
        if nullable_num not in t or (
            t[nullable_num] is not None and not _is_finite_num(t[nullable_num])
        ):
            raise TypeError(
                f"tenure {nullable_num} must be present as a finite number or null"
            )
    for req_num in (
        "discharge_uah",
        "charge_uah",
        "calendar_score",
        "soc_hours",
        "soc_hours_sum",
        "seconds_ge_90",
        "seconds_observed",
    ):
        if req_num not in t or not _is_finite_num(t[req_num]):
            raise TypeError(f"tenure {req_num} must be a finite number")
    if "samples" not in t or not _is_int(t["samples"]):
        raise TypeError("tenure samples must be an integer")
    for opt_num in ("last_charge_uah", "last_charge_full_uah", "last_capacity"):
        if t.get(opt_num) is not None and not _is_finite_num(t[opt_num]):
            raise TypeError(f"tenure {opt_num} must be a finite number or null")


def _validate_pack_entry(p):
    if not isinstance(p, dict):
        raise TypeError("packs entries must be objects")
    if "retired" not in p or not isinstance(p["retired"], bool):
        raise TypeError("pack entry must carry boolean retired")
    if "label" not in p or not isinstance(p["label"], str):
        raise TypeError("pack entry must carry string label")
    for opt_str in ("first_seen", "notes"):
        if opt_str in p and not isinstance(p[opt_str], str):
            raise TypeError(f"pack {opt_str} must be a string")
    for opt_nullable_str in ("fingerprint", "identity_unreadable_by", "twin_fp"):
        if p.get(opt_nullable_str) is not None and not isinstance(
            p[opt_nullable_str], str
        ):
            raise TypeError(f"pack {opt_nullable_str} must be a string or null")
    if "identity_unreadable" in p and not isinstance(p["identity_unreadable"], bool):
        raise TypeError("pack identity_unreadable must be a boolean")
    for opt_num in ("removed_at_soc", "removed_ts"):
        if p.get(opt_num) is not None and not _is_finite_num(p[opt_num]):
            raise TypeError(f"pack {opt_num} must be a finite number or null")
    fw = p.get("fw_cycles")
    if fw is not None:
        if not isinstance(fw, dict):
            raise TypeError("pack fw_cycles must be an object or null")
        if (
            not _is_int(fw.get("value"))
            or not _is_int(fw.get("first_value"))
            or not _is_finite_num(fw.get("efc_at_first"))
        ):
            raise TypeError("pack fw_cycles missing required numeric fields")
        if fw.get("changed_ts") is not None and not isinstance(fw["changed_ts"], str):
            raise TypeError("pack fw_cycles.changed_ts must be a string or null")
        if fw.get("first_ts") is not None and not isinstance(fw["first_ts"], str):
            raise TypeError("pack fw_cycles.first_ts must be a string or null")
        if fw.get("source") is not None and not isinstance(fw["source"], str):
            raise TypeError("pack fw_cycles.source must be a string or null")


def _validate_firmware_entry(rec):
    if not isinstance(rec, dict):
        raise TypeError("firmware entries must be objects")
    if "ts" not in rec or not isinstance(rec["ts"], str):
        raise TypeError("firmware entry must carry string ts")
    for band_key in ("requested", "observed"):
        if band_key not in rec:
            raise TypeError(f"firmware entry missing {band_key}")
        val = rec[band_key]
        if val is not None and not _is_band(val):
            raise TypeError(f"firmware {band_key} must be [int, int] or null")
    for opt_str in ("error", "boot_id"):
        if rec.get(opt_str) is not None and not isinstance(rec[opt_str], str):
            raise TypeError(f"firmware {opt_str} must be a string or null")


def _validate_last_bat(bval):
    if not isinstance(bval, dict):
        raise TypeError("last.bats entries must be objects")
    for req_num in ("charge_now_uah", "capacity"):
        if req_num not in bval or (
            bval[req_num] is not None and not _is_finite_num(bval[req_num])
        ):
            raise TypeError(
                f"last.bats.{req_num} must be present as a finite number or null"
            )
    for opt_num in (
        "charge_full_uah",
        "charge_full_design_uah",
        "voltage_now_uv",
        "voltage_min_design_uv",
        "current_now_ua",
        "temp_dc",
    ):
        if bval.get(opt_num) is not None and not _is_finite_num(bval[opt_num]):
            raise TypeError(f"last.bats.{opt_num} must be a finite number or null")
    for opt_str in ("status", "eppid", "serial", "model", "cycle_source"):
        if bval.get(opt_str) is not None and not isinstance(bval[opt_str], str):
            raise TypeError(f"last.bats.{opt_str} must be a string or null")
    for opt_int in ("cycle_count", "present"):
        if bval.get(opt_int) is not None and not _is_int(bval[opt_int]):
            raise TypeError(f"last.bats.{opt_int} must be an integer or null")


def _validate_state_structure(state):
    if not isinstance(state, dict):
        raise TypeError("top level must be a JSON object")
    ver = state.get("version", 1)
    if not _is_int(ver):
        raise TypeError("version must be an integer")
    if state.get("created") is not None and not isinstance(state["created"], str):
        raise TypeError("created must be a string or null")
    if "events" in state:
        evs = state["events"]
        if not isinstance(evs, list):
            raise TypeError("events must be a list of objects")
        for e in evs:
            if not isinstance(e, dict):
                raise TypeError("events entries must be objects")
            if not (
                isinstance(e.get("ts"), str)
                and isinstance(e.get("kind"), str)
                and isinstance(e.get("detail"), str)
            ):
                raise TypeError("events entries must carry string ts, kind, and detail")
            if "id" in e and not _is_int(e["id"]):
                raise TypeError("events entry id must be an integer")
    packs = None
    if "packs" in state:
        packs = state["packs"]
        if not isinstance(packs, dict):
            raise TypeError("packs must be a mapping of objects")
        for k, p in packs.items():
            if not isinstance(k, str):
                raise TypeError("packs keys must be strings")
            _validate_pack_entry(p)
    tenures_by_id = {}
    if "tenures" in state:
        tens = state["tenures"]
        if not isinstance(tens, list):
            raise TypeError("tenures must be a list of objects")
        for t in tens:
            _validate_tenure_entry(t, packs)
            if t["id"] in tenures_by_id:
                raise ValueError(f"duplicate tenure id {t['id']!r}")
            tenures_by_id[t["id"]] = t
    slots = None
    if "slots" in state:
        slots = state["slots"]
        if not isinstance(slots, dict):
            raise TypeError("slots must be an object")
        for slot, v in slots.items():
            if not isinstance(slot, str):
                raise TypeError("slots keys must be strings")
            if ver < 2:
                if v is not None and not isinstance(v, dict):
                    raise TypeError("v1 slots entries must be objects or null")
            elif v is not None:
                if not _is_int(v):
                    raise TypeError("slots entries must be integers or null")
                if v not in tenures_by_id:
                    raise ValueError(f"slots references unknown tenure {v!r}")
                ref = tenures_by_id[v]
                if ref["slot"] != slot:
                    raise ValueError(
                        f"slots.{slot} references tenure {v} belonging to {ref['slot']}"
                    )
                if ref["end_ts"] is not None:
                    raise ValueError(f"slots.{slot} references closed tenure {v}")
    for t in tenures_by_id.values():
        dq = t.get("deferred_question")
        if dq is not None:
            if t["end_ts"] is not None:
                if not isinstance(dq, dict):
                    raise TypeError(
                        "closed tenure deferred_question must be an object or null"
                    )
                continue
            _validate_pending_entry(dq, tenures_by_id, packs, expected_slot=t["slot"])
            if dq["tenure_id"] != t["id"]:
                raise ValueError(
                    f"deferred_question tenure_id {dq['tenure_id']!r} != tenure id {t['id']!r}"
                )
            if not isinstance(slots, dict) or slots.get(t["slot"]) != t["id"]:
                raise ValueError(
                    f"deferred_question tenure {t['id']!r} is not active in slots.{t['slot']}"
                )
    if "pending" in state:
        pend = state["pending"]
        if not isinstance(pend, dict):
            raise TypeError("pending must be a mapping of objects")
        for slot, q in pend.items():
            if not isinstance(slot, str):
                raise TypeError("pending keys must be strings")
            _validate_pending_entry(q, tenures_by_id, packs, expected_slot=slot)
            ref = tenures_by_id[q["tenure_id"]]
            if ref["end_ts"] is not None:
                raise ValueError(
                    f"pending.{slot} references closed tenure {q['tenure_id']!r}"
                )
            if not isinstance(slots, dict) or slots.get(slot) != q["tenure_id"]:
                raise ValueError(
                    f"pending.{slot} tenure {q['tenure_id']!r} does not match slots.{slot}"
                )
    if "firmware" in state:
        fw = state["firmware"]
        if not isinstance(fw, dict):
            raise TypeError("firmware must be an object")
        for rec in fw.values():
            _validate_firmware_entry(rec)
    if state.get("policy") is not None:
        pol = state["policy"]
        if not isinstance(pol, dict) or not isinstance(pol.get("ts"), str):
            raise TypeError("policy must be null or an object with string ts")
        for opt_str in ("profile", "mode"):
            if pol.get(opt_str) is not None and not isinstance(pol[opt_str], str):
                raise TypeError(f"policy.{opt_str} must be a string or null")
        if pol.get("roles") is not None:
            roles = pol["roles"]
            if not isinstance(roles, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in roles.items()
            ):
                raise TypeError("policy.roles must map strings to strings")
        if pol.get("bands") is not None:
            bands = pol["bands"]
            if not isinstance(bands, dict) or not all(
                isinstance(k, str) and _is_band(v) for k, v in bands.items()
            ):
                raise TypeError("policy.bands must map strings to [int, int]")
    if "overnight" in state and state["overnight"] is not None:
        ov = state["overnight"]
        if not isinstance(ov, dict):
            raise TypeError("overnight must be an object or null")
        if "phase" in ov and not isinstance(ov["phase"], str):
            raise TypeError("overnight.phase must be a string")
        if (
            "manual" in ov
            and ov["manual"] is not None
            and not isinstance(ov["manual"], str)
        ):
            raise TypeError("overnight.manual must be a string or null")
        for ov_ts in (
            "since_ts",
            "topoff_start_ts",
            "leave_ts",
            "leave_at_override_ts",
        ):
            if ov.get(ov_ts) is not None and not _is_finite_num(ov[ov_ts]):
                raise TypeError(f"overnight.{ov_ts} must be a finite number or null")
        if "charge_ua" in ov:
            cua = ov["charge_ua"]
            if not isinstance(cua, dict) or not all(
                isinstance(k, str)
                and isinstance(lst, list)
                and all(_is_finite_num(x) for x in lst)
                for k, lst in cua.items()
            ):
                raise TypeError("overnight.charge_ua must map slots to numeric lists")
    if "identity" in state and state["identity"] is not None:
        ident = state["identity"]
        if not isinstance(ident, dict):
            raise TypeError("identity must be an object or null")
        if "twin_samples" in ident and not _is_int(ident["twin_samples"]):
            raise TypeError("identity.twin_samples must be an integer")
        if ident.get("twin_fp") is not None and not isinstance(ident["twin_fp"], str):
            raise TypeError("identity.twin_fp must be a string or null")
        for flag_key in ("eppid_only", "twin_by_source"):
            if flag_key in ident and not isinstance(ident[flag_key], bool):
                raise TypeError(f"identity.{flag_key} must be a boolean")
        if "slots" in ident:
            id_slots = ident["slots"]
            if not isinstance(id_slots, dict):
                raise TypeError("identity.slots must be an object")
            for k, rec in id_slots.items():
                if not isinstance(k, str):
                    raise TypeError("identity.slots keys must be strings")
                if rec is not None:
                    if (
                        not isinstance(rec, dict)
                        or not isinstance(rec.get("fp"), str)
                        or not _is_int(rec.get("n"))
                    ):
                        raise TypeError(
                            "identity.slots entries must be null or {fp, n}"
                        )
                    if rec.get("model") is not None and not isinstance(
                        rec["model"], str
                    ):
                        raise TypeError("identity.slots model must be a string or null")
    if state.get("last") is not None:
        last = state["last"]
        if (
            not isinstance(last, dict)
            or not _is_finite_num(last.get("ts"))
            or "ac_online" not in last
            or (last["ac_online"] is not None and not _is_int(last["ac_online"]))
            or not isinstance(last.get("bats"), dict)
        ):
            raise TypeError("last sample missing required typed fields")
        for bval in last["bats"].values():
            _validate_last_bat(bval)
    if "discharge_first" in state:
        df = state["discharge_first"]
        if not isinstance(df, dict) or not all(
            isinstance(k, str) and _is_int(v) for k, v in df.items()
        ):
            raise TypeError("discharge_first must map strings to integers")
    for bool_key in ("session_open", "session_credited"):
        if bool_key in state and not isinstance(state[bool_key], bool):
            raise TypeError(f"{bool_key} must be a boolean")
    for int_key in ("sessions", "next_tenure_id", "next_event_id", "absent_samples"):
        if int_key in state and not _is_int(state[int_key]):
            raise TypeError(f"{int_key} must be an integer")
    for ts_key in (
        "ac_run_start_ts",
        "profile_switched_ts",
        "one_off_revert_hours",
        "battery_run_start_ts",
        "last_battery_stint_end_ts",
        "revert_warned_ts",
        "absent_since_ts",
    ):
        if state.get(ts_key) is not None and not _is_finite_num(state[ts_key]):
            raise TypeError(f"{ts_key} must be a finite number or null")
    if state.get("config_error") is not None and not isinstance(
        state["config_error"], str
    ):
        raise TypeError("config_error must be a string or null")
    if state.get("config_snapshot") is not None and not isinstance(
        state["config_snapshot"], dict
    ):
        raise TypeError("config_snapshot must be an object or null")


def _parse_state_bytes(raw):
    state = json.loads(
        raw.decode("utf-8"),
        object_pairs_hook=_reject_dup_keys,
        parse_constant=_reject_nonfinite,
        parse_float=_parse_finite_float,
        parse_int=_parse_bounded_int,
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
    for t in state.get("tenures", []):
        if t.get("end_ts") is not None:
            t.pop("deferred_question", None)
    if state.get("config_snapshot") is not None:
        from dbb import config as cfg_mod

        try:
            cfg_mod.validate(state["config_snapshot"])
        except cfg_mod.ConfigError:
            state["config_snapshot"] = None
        else:
            cfg_mod._fill_optional(state["config_snapshot"])
    return state


def _load_and_finalize(path):
    return _finalize_loaded_state(_parse_state_file(path))


def load_state():
    bak = STATE_FILE.with_name(STATE_FILE.name + ".bak")
    try:
        return _load_and_finalize(STATE_FILE)
    except FileNotFoundError:
        try:
            recovered = _load_and_finalize(bak)
        except FileNotFoundError:
            return new_state()
        except PermissionError:
            sys.exit(
                f"error: {STATE_FILE} missing and cannot read {bak} as this user.\n"
                f"       Fix the install with: sudo chmod 644 {bak}"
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
            sys.exit(f"error: {STATE_FILE} missing and cannot read {bak}: {e}")
        print(
            f"warning: {STATE_FILE} missing; recovered from {bak}",
            file=sys.stderr,
        )
        return recovered
    except PermissionError:
        if not os.access(STATE_DIR, os.R_OK | os.X_OK):
            sys.exit(
                f"error: cannot read {STATE_DIR} as this user.\n"
                f"       Fix the install with: sudo chmod 2775 {STATE_DIR}"
            )
        sys.exit(
            f"error: cannot read {STATE_FILE} as this user.\n"
            f"       Fix the install with: sudo chmod 644 {STATE_FILE}"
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
    Opened read-only with owner-only mode 0o600; root aligns ownership to the
    service account so a stray `sudo` run never locks the service out."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = STATE_DIR / "state.lock"
    flags = (
        os.O_RDONLY
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(os.fspath(lock_path), flags, 0o600)
    locked = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeFileError(f"{lock_path}: not a regular file")
        inherit_dir_owner_if_root(fd, STATE_DIR)
        try:
            os.fchmod(fd, 0o600)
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
    except PermissionError:
        raise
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
        atomic_write_bytes(bak, old_bytes, 0o644)
    # Files stay 0o644 (owner-writable, world-readable for the applet); root
    # runs align ownership to the service account via inherit_dir_owner_if_root.
    atomic_write_text(
        STATE_FILE,
        json.dumps(state, indent=2, sort_keys=True),
        0o644,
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
    fd = os.open(os.fspath(log), flags, 0o644)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafeFileError(f"{log}: not a regular file")
        new = st.st_size == 0
        inherit_dir_owner_if_root(fd, STATE_DIR)
        try:
            os.fchmod(fd, 0o644)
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

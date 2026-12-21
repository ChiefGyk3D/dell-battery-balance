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
"""System-wide configuration: /etc/dell-battery-balance/config.toml."""

import copy
import json
import math
import os
import re
from pathlib import Path

import tomllib

from dbb.io import (
    MAX_CONFIG_BYTES,
    UnsafeFileError,
    atomic_write_bytes,
    atomic_write_text,
    read_bounded_stream,
    read_regular_file,
)
from dbb.sysfs import START_MAX, START_MIN, STOP_MAX, STOP_MIN

CONFIG_DIR = Path(os.environ.get("DBB_CONFIG_DIR", "/etc/dell-battery-balance"))
CONFIG_FILE = CONFIG_DIR / "config.toml"

SLOTS = ("BAT0", "BAT1")
ROLES = ("neutral", "protect", "work")
PROFILE_NAME_RE = re.compile(r"^[a-z0-9_][a-z0-9_-]{0,31}$")

SAMPLE_INTERVAL_MIN = 10
SAMPLE_INTERVAL_MAX = 3600
SAMPLE_LOG_YEARS_MIN = 1
SAMPLE_LOG_YEARS_MAX = 100
BENCH_TEMP_MIN = -20.0
BENCH_TEMP_MAX = 85.0
MARGIN_MIN_MAX = 360

GENERAL_KEYS = {
    "active_profile": str,
    "previous_profile": str,
    "deadband_efc": float,
    "auto_balance": bool,
    "sample_interval_s": int,
    "bench_temp_c": float,
    "bios_password_file": str,
    "firmware_write_needs_reboot": bool,
    "sample_log_years": int,
    "topoff_resuspend": bool,
}
# Keys added after 0.3.0: a config.toml written before they existed must
# still load, so they are optional on read and filled in by load()/load_json().
GENERAL_OPTIONAL = {"sample_log_years": 3, "topoff_resuspend": True}
PROFILE_KEYS = {
    "label",
    "description",
    "balancing",
    "bands",
    "revert",
    "pins",
    "overnight",
}
REVERT_KEYS = {"after_hours", "on_ac_hours", "to"}
OVERNIGHT_KEYS = {"mode", "leave_at", "night_from", "hold", "margin_min"}
OVERNIGHT_MODES = ("topoff", "full")
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
DEFAULT_OVERNIGHT = {
    "mode": "topoff",
    "leave_at": "07:00",
    "night_from": "23:00",
    "hold": [70, 80],
    "margin_min": 30,
}


class ConfigError(ValueError):
    pass


def default_config():
    return copy.deepcopy(
        {
            "general": {
                "active_profile": "daily",
                "previous_profile": "daily",
                "deadband_efc": 0.5,
                "auto_balance": True,
                "sample_interval_s": 120,
                "bench_temp_c": 25.0,
                "bios_password_file": "",
                "firmware_write_needs_reboot": False,
                "sample_log_years": 3,
                "topoff_resuspend": True,
            },
            "profiles": {
                "daily": {
                    "label": "Daily",
                    "description": "Docked / desk. Wear balancing on.",
                    "balancing": True,
                    "bands": {
                        "neutral": [50, 80],
                        "protect": [50, 60],
                        "work": [80, 90],
                    },
                },
                "field": {
                    "label": "Field / Conference",
                    "description": "Maximum runtime. Wear protection off.",
                    "balancing": False,
                    "bands": {"all": [90, 100]},
                    "revert": {"after_hours": 72, "on_ac_hours": 12, "to": "previous"},
                },
                "conference": {
                    "label": "Conference",
                    "description": "Con week. Full by day, held overnight, topped off before you leave.",
                    "balancing": False,
                    "bands": {"all": [90, 100]},
                    "revert": {"after_hours": 168, "on_ac_hours": 12, "to": "previous"},
                    "overnight": copy.deepcopy(DEFAULT_OVERNIGHT),
                },
                "travel": {
                    "label": "Travel",
                    "description": "Reserve without the 100% float.",
                    "balancing": True,
                    "bands": {
                        "neutral": [70, 90],
                        "protect": [60, 80],
                        "work": [80, 95],
                    },
                },
                "storage": {
                    "label": "Storage",
                    "description": "Long idle. Least wear.",
                    "balancing": False,
                    "bands": {"all": [50, 55]},
                },
            },
        }
    )


def profile_type(profile):
    if profile.get("overnight"):
        return "conference"
    return "fixed" if "all" in profile.get("bands", {}) else "balancing"


# ---------------------------------------------------------------- validation


def _band(path, v):
    if (
        not isinstance(v, list)
        or len(v) != 2
        or not all(isinstance(x, int) and not isinstance(x, bool) for x in v)
    ):
        raise ConfigError(f"{path}: must be [start, stop] integers")
    start, stop = v
    if not START_MIN <= start <= START_MAX:
        raise ConfigError(f"{path}: start {start} outside {START_MIN}-{START_MAX}")
    if not STOP_MIN <= stop <= STOP_MAX:
        raise ConfigError(f"{path}: stop {stop} outside {STOP_MIN}-{STOP_MAX}")
    if start >= stop:
        raise ConfigError(f"{path}: start must be below stop")


def _typed(path, v, t):
    if t is float:
        ok = isinstance(v, (int, float)) and not isinstance(v, bool)
        if ok:
            try:
                finite = math.isfinite(v)
            except (OverflowError, ValueError, TypeError) as e:
                raise ConfigError(f"{path}: must be a finite number") from e
            if not finite:
                raise ConfigError(f"{path}: must be a finite number")
    elif t is int:
        ok = isinstance(v, int) and not isinstance(v, bool)
    else:
        ok = isinstance(v, t)
    if not ok:
        raise ConfigError(f"{path}: expected {t.__name__}")


def validate(cfg):
    if not isinstance(cfg, dict):
        raise ConfigError("config: must be a table")
    unknown_top = set(cfg) - {"general", "profiles"}
    if unknown_top:
        key = min(unknown_top)
        raise ConfigError(f"{key}: unknown top-level key")
    g = cfg.get("general")
    if not isinstance(g, dict):
        raise ConfigError("general: must be a table")
    for k in g:
        if k not in GENERAL_KEYS:
            raise ConfigError(f"general.{k}: unknown key")
    for k, t in GENERAL_KEYS.items():
        if k not in g:
            if k in GENERAL_OPTIONAL:
                continue
            raise ConfigError(f"general.{k}: missing")
        _typed(f"general.{k}", g[k], t)
    if g["deadband_efc"] < 0:
        raise ConfigError("general.deadband_efc: must be >= 0")
    if not SAMPLE_INTERVAL_MIN <= g["sample_interval_s"] <= SAMPLE_INTERVAL_MAX:
        raise ConfigError(
            f"general.sample_interval_s: must be {SAMPLE_INTERVAL_MIN}-{SAMPLE_INTERVAL_MAX}"
        )
    if not BENCH_TEMP_MIN <= g["bench_temp_c"] <= BENCH_TEMP_MAX:
        raise ConfigError(
            f"general.bench_temp_c: must be {BENCH_TEMP_MIN:g} to {BENCH_TEMP_MAX:g}"
        )
    log_years = g.get("sample_log_years", 1)
    if not SAMPLE_LOG_YEARS_MIN <= log_years <= SAMPLE_LOG_YEARS_MAX:
        raise ConfigError(
            f"general.sample_log_years: must be {SAMPLE_LOG_YEARS_MIN}-{SAMPLE_LOG_YEARS_MAX} "
            "(whole years of sample logs to keep)"
        )

    profiles = cfg.get("profiles")
    if not isinstance(profiles, dict):
        raise ConfigError("profiles: must be a table")
    if "daily" not in profiles:
        raise ConfigError("profiles.daily: required")
    for name, p in profiles.items():
        base = f"profiles.{name}"
        if not isinstance(name, str) or not PROFILE_NAME_RE.match(name):
            raise ConfigError(f"{base}: bad profile name {name!r}")
        if not isinstance(p, dict):
            raise ConfigError(f"{base}: must be a table")
        for k in p:
            if k not in PROFILE_KEYS:
                raise ConfigError(f"{base}.{k}: unknown key")
        for k in ("label", "balancing", "bands"):
            if k not in p:
                raise ConfigError(f"{base}.{k}: missing")
        _typed(f"{base}.label", p["label"], str)
        _typed(f"{base}.description", p.get("description", ""), str)
        _typed(f"{base}.balancing", p["balancing"], bool)
        bands = p["bands"]
        if not isinstance(bands, dict):
            raise ConfigError(f"{base}.bands: must be a table")
        if "all" in bands:
            if set(bands) != {"all"}:
                raise ConfigError(
                    f"{base}.bands: 'all' cannot be mixed with role bands"
                )
            if p["balancing"]:
                raise ConfigError(
                    f"{base}.balancing: must be false for a fixed profile"
                )
            _band(f"{base}.bands.all", bands["all"])
        else:
            for r in ROLES:
                if r not in bands:
                    raise ConfigError(f"{base}.bands.{r}: missing")
                _band(f"{base}.bands.{r}", bands[r])
            if set(bands) - set(ROLES):
                raise ConfigError(
                    f"{base}.bands: unknown roles {sorted(set(bands) - set(ROLES))}"
                )
            if not p["balancing"]:
                raise ConfigError(
                    f"{base}.balancing: must be true for a balancing profile"
                )
        if "revert" in p:
            rv = p["revert"]
            if not isinstance(rv, dict):
                raise ConfigError(f"{base}.revert: must be a table")
            for k in rv:
                if k not in REVERT_KEYS:
                    raise ConfigError(f"{base}.revert.{k}: unknown key")
            if "after_hours" not in rv and "on_ac_hours" not in rv:
                raise ConfigError(
                    f"{base}.revert: needs after_hours and/or on_ac_hours"
                )
            for k in ("after_hours", "on_ac_hours"):
                if k in rv:
                    _typed(f"{base}.revert.{k}", rv[k], float)
                    if rv[k] <= 0:
                        raise ConfigError(f"{base}.revert.{k}: must be > 0")
            to = rv.get("to", "previous")
            if not isinstance(to, str):
                raise ConfigError(f"{base}.revert.to: expected str")
            if to == name:
                raise ConfigError(f"{base}.revert.to: profile cannot revert to itself")
            if to != "previous" and to not in profiles:
                raise ConfigError(f"{base}.revert.to: unknown profile {to!r}")
        if "pins" in p and not isinstance(p["pins"], dict):
            raise ConfigError(f"{base}.pins: must be a table")
        for slot, pin in p.get("pins", {}).items():
            pb = f"{base}.pins.{slot}"
            if slot not in SLOTS:
                raise ConfigError(f"{pb}: unknown slot")
            if not isinstance(pin, dict):
                raise ConfigError(f"{pb}: must be a table")
            has_role, has_band = "role" in pin, ("start" in pin or "stop" in pin)
            if has_role == has_band:
                raise ConfigError(f"{pb}: exactly one of role or start/stop")
            if has_role:
                if set(pin) != {"role"} or pin["role"] not in ROLES:
                    raise ConfigError(f"{pb}.role: must be one of {ROLES}")
            else:
                if set(pin) != {"start", "stop"}:
                    raise ConfigError(f"{pb}: needs both start and stop")
                _band(pb, [pin["start"], pin["stop"]])
        if "overnight" in p:
            ov = p["overnight"]
            ob = f"{base}.overnight"
            if not isinstance(ov, dict):
                raise ConfigError(f"{ob}: must be a table")
            if "all" not in bands:
                raise ConfigError(
                    f"{ob}: only a fixed profile (bands.all) can have an overnight table"
                )
            for k in ov:
                if k not in OVERNIGHT_KEYS:
                    raise ConfigError(f"{ob}.{k}: unknown key")
            for k in sorted(OVERNIGHT_KEYS):
                if k not in ov:
                    raise ConfigError(f"{ob}.{k}: missing")
            if ov["mode"] not in OVERNIGHT_MODES:
                raise ConfigError(
                    f"{ob}.mode: must be one of {', '.join(OVERNIGHT_MODES)}"
                )
            for k in ("leave_at", "night_from"):
                if not isinstance(ov[k], str) or not HHMM_RE.match(ov[k]):
                    raise ConfigError(f"{ob}.{k}: must be HH:MM (24-hour)")
            if ov["leave_at"] == ov["night_from"]:
                raise ConfigError(f"{ob}.leave_at: must differ from night_from")
            _band(f"{ob}.hold", ov["hold"])
            _typed(f"{ob}.margin_min", ov["margin_min"], int)
            if ov["margin_min"] < 0:
                raise ConfigError(f"{ob}.margin_min: must be >= 0")
            if ov["margin_min"] > MARGIN_MIN_MAX:
                raise ConfigError(f"{ob}.margin_min: must be <= {MARGIN_MIN_MAX}")
    for name, p in profiles.items():
        if "revert" not in p:
            continue
        seen = {name}
        cur = p["revert"].get("to", "previous")
        while cur != "previous" and cur in profiles:
            if cur in seen:
                raise ConfigError(
                    f"profiles.{name}.revert.to: revert cycle detected involving {cur!r}"
                )
            seen.add(cur)
            nxt = profiles[cur].get("revert")
            if not nxt:
                break
            cur = nxt.get("to", "previous")
    for k in ("active_profile", "previous_profile"):
        if g[k] not in profiles:
            raise ConfigError(f"general.{k}: unknown profile {g[k]!r}")


# --------------------------------------------------------------- load / emit


def load(path=CONFIG_FILE, must_exist=False):
    path = Path(path)
    try:
        raw = read_regular_file(path, MAX_CONFIG_BYTES)
    except FileNotFoundError as e:
        if must_exist:
            raise ConfigError(f"{path}: not found or unreadable") from e
        return default_config()
    except OSError as e:
        # An unsearchable directory, symlink, FIFO, or oversized file is not
        # "no config": say so, so the caller records a config_error instead
        # of silently defaulting.
        if must_exist and not isinstance(e, UnsafeFileError):
            raise ConfigError(f"{path}: not found or unreadable ({e})") from e
        raise ConfigError(f"{path}: {e}") from e
    try:
        cfg = tomllib.loads(raw.decode("utf-8"))
    except (
        tomllib.TOMLDecodeError,
        UnicodeDecodeError,
        RecursionError,
        OverflowError,
        ValueError,
    ) as e:
        raise ConfigError(f"{path}: {e}") from e
    validate(cfg)
    return _fill_optional(cfg)


def _fill_optional(cfg):
    for k, v in GENERAL_OPTIONAL.items():
        cfg["general"].setdefault(k, v)
    return cfg


def _reject_dup_keys(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ConfigError(f"duplicate key {k!r}")
        obj[k] = v
    return obj


def _reject_nonfinite(val):
    raise ConfigError(f"non-finite number {val!r}")


def _parse_finite_float(text):
    val = float(text)
    if not math.isfinite(val):
        raise ConfigError(f"non-finite float {text!r}")
    return val


def _parse_bounded_int(text):
    val = int(text)
    try:
        if not math.isfinite(val):
            raise ConfigError(f"non-finite integer {text!r}")
    except OverflowError as e:
        raise ConfigError(f"integer out of float range {text!r}") from e
    return val


def _parse_json_bytes(raw, label):
    try:
        cfg = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_reject_dup_keys,
            parse_constant=_reject_nonfinite,
            parse_float=_parse_finite_float,
            parse_int=_parse_bounded_int,
        )
    except ConfigError as e:
        raise ConfigError(f"{label}: {e}") from e
    except (
        json.JSONDecodeError,
        UnicodeDecodeError,
        RecursionError,
        OverflowError,
        ValueError,
        TypeError,
    ) as e:
        raise ConfigError(f"{label}: {e}") from e
    if not isinstance(cfg, dict):
        raise ConfigError(f"{label}: top level must be an object")
    validate(cfg)
    return _fill_optional(cfg)


def load_json(path):
    """A candidate config as a JSON document with the TOML's exact shape.

    The applet's config dialog submits these so that only Python ever emits
    TOML. Same strict validation as load(); the path is named on any I/O or
    parse error so the dialog can show it."""
    path = Path(path)
    try:
        raw = read_regular_file(path, MAX_CONFIG_BYTES)
    except FileNotFoundError as e:
        raise ConfigError(f"{path}: not found or unreadable") from e
    except UnsafeFileError as e:
        raise ConfigError(str(e)) from e
    except OSError as e:
        raise ConfigError(f"{path}: not found or unreadable ({e})") from e
    return _parse_json_bytes(raw, path)


def load_json_stream(stream, name="<stdin>"):
    """Load a candidate JSON config from a bounded stream (e.g. stdin)."""
    try:
        raw = read_bounded_stream(stream, MAX_CONFIG_BYTES, name=name)
    except OSError as e:
        raise ConfigError(str(e)) from e
    return _parse_json_bytes(raw, name)


def _val(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        s = repr(v)
        return s if ("." in s or "e" in s) else s + ".0"
    if isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, list):
        return "[" + ", ".join(_val(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{k} = {_val(x)}" for k, x in v.items()) + " }"
    raise ConfigError(f"cannot emit {type(v).__name__}")


def emit(cfg):
    out = ["[general]"]
    for k in GENERAL_KEYS:
        if k in cfg["general"]:
            out.append(f"{k} = {_val(cfg['general'][k])}")
    for name in sorted(cfg["profiles"]):
        p = cfg["profiles"][name]
        out += ["", f"[profiles.{name}]"]
        for k in ("label", "description", "balancing"):
            if k in p:
                out.append(f"{k} = {_val(p[k])}")
        for k in sorted(p.get("bands", {})):
            out.append(f"bands.{k} = {_val(p['bands'][k])}")
        for k in ("after_hours", "on_ac_hours", "to"):
            if k in p.get("revert", {}):
                out.append(f"revert.{k} = {_val(p['revert'][k])}")
        for k in ("mode", "leave_at", "night_from", "hold", "margin_min"):
            if k in p.get("overnight", {}):
                out.append(f"overnight.{k} = {_val(p['overnight'][k])}")
        for slot in sorted(p.get("pins", {})):
            out.append(f"pins.{slot} = {_val(p['pins'][slot])}")
    return "\n".join(out) + "\n"


def save(cfg, path=CONFIG_FILE):
    validate(cfg)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        old_bytes = read_regular_file(path, MAX_CONFIG_BYTES)
    except FileNotFoundError:
        old_bytes = None
    if old_bytes is not None:
        # Rename the backup into place rather than opening it for writing: a
        # .bak left root-owned by a stray `sudo` run would otherwise raise
        # PermissionError for the service account on every later save.
        bak = path.with_name(path.name + ".bak")
        atomic_write_bytes(bak, old_bytes, 0o664)
    atomic_write_text(path, emit(cfg), 0o664)


def _resolve_type(key):
    """Resolve the expected type for a dotted key path, or None if unknown."""
    parts = key.split(".")
    if len(parts) == 2 and parts[0] == "general":
        return GENERAL_KEYS.get(parts[1])
    if len(parts) >= 3 and parts[0] == "profiles":
        rest = parts[2:]
        if len(rest) == 1:
            k = rest[0]
            if k == "label" or k == "description":
                return str
            elif k == "balancing":
                return bool
        elif len(rest) == 2 and rest[0] == "bands":
            return list
        elif len(rest) >= 2 and rest[0] == "revert":
            if rest[1] in ("after_hours", "on_ac_hours"):
                return float
            elif rest[1] == "to":
                return str
        elif len(rest) == 2 and rest[0] == "overnight":
            return {
                "mode": str,
                "leave_at": str,
                "night_from": str,
                "hold": list,
                "margin_min": int,
            }.get(rest[1])
        elif len(rest) >= 2 and rest[0] == "pins":
            if len(rest) == 3 and rest[2] == "role":
                return str
            elif len(rest) == 3 and rest[2] in ("start", "stop"):
                return int
    return None


def _coerce_to_type(raw, target_type, key):
    """Coerce raw string to target_type, or raise ConfigError."""
    s = raw.strip()
    if target_type is str:
        return s
    elif target_type is bool:
        if s.lower() == "true":
            return True
        elif s.lower() == "false":
            return False
        else:
            raise ConfigError(f"{key}: expected true or false, got {s!r}")
    elif target_type is int:
        try:
            return int(s)
        except (ValueError, OverflowError):
            raise ConfigError(f"{key}: expected int, got {s!r}")
    elif target_type is float:
        try:
            val = float(s)
        except (ValueError, OverflowError):
            raise ConfigError(f"{key}: expected float, got {s!r}")
        if not math.isfinite(val):
            raise ConfigError(f"{key}: expected finite float, got {s!r}")
        return val
    elif target_type is list:
        parts = s.split(",")
        if len(parts) != 2:
            raise ConfigError(f"{key}: expected two values as a,b, got {s!r}")
        try:
            return [int(p.strip()) for p in parts]
        except (ValueError, OverflowError):
            raise ConfigError(f"{key}: expected two ints as a,b, got {s!r}")
    return s


OFF_WORDS = ("none", "off", "false", "")


def set_dotted(cfg, key, raw):
    parts = key.split(".")
    # Removing auto-revert is a first-class edit, not a validation trap:
    #   profiles.X.revert=none                      drops the whole table
    #   profiles.X.revert.after_hours=none (or 0)   drops that trigger; when no
    #   trigger is left the table goes too, since a revert with no trigger is
    #   meaningless (validate() rejects it).
    word = raw.strip().lower()
    if (
        len(parts) == 3
        and parts[0] == "profiles"
        and parts[2] == "revert"
        and word in OFF_WORDS
    ):
        if parts[1] not in cfg.get("profiles", {}):
            raise ConfigError(f"{key}: no profile {parts[1]!r}")
        cfg["profiles"][parts[1]].pop("revert", None)
        return
    if (
        len(parts) == 4
        and parts[0] == "profiles"
        and parts[2] == "revert"
        and parts[3] in ("after_hours", "on_ac_hours")
        and word in OFF_WORDS + ("0", "0.0")
    ):
        if parts[1] not in cfg.get("profiles", {}):
            raise ConfigError(f"{key}: no profile {parts[1]!r}")
        prof = cfg["profiles"][parts[1]]
        rv = prof.get("revert")
        if rv:
            rv.pop(parts[3], None)
            if not rv.get("after_hours") and not rv.get("on_ac_hours"):
                del prof["revert"]
        return
    if len(parts) == 3 and parts[0] == "profiles" and parts[2] == "overnight":
        if parts[1] not in cfg.get("profiles", {}):
            raise ConfigError(f"{key}: no profile {parts[1]!r}")
        prof = cfg["profiles"][parts[1]]
        if word in OFF_WORDS:
            prof.pop("overnight", None)
            return
        if word == "default":
            prof["overnight"] = copy.deepcopy(DEFAULT_OVERNIGHT)
            return
        raise ConfigError(
            f"{key}: use 'default' to add the table or 'none' to remove it"
        )
    if len(parts) == 4 and parts[0] == "profiles" and parts[2] == "overnight":
        if parts[1] not in cfg.get("profiles", {}):
            raise ConfigError(f"{key}: no profile {parts[1]!r}")
        prof = cfg["profiles"][parts[1]]
        if "overnight" not in prof:
            prof["overnight"] = copy.deepcopy(DEFAULT_OVERNIGHT)
    node = cfg
    for p in parts[:-1]:
        node = node.setdefault(p, {})
        if not isinstance(node, dict):
            raise ConfigError(f"{key}: {p} is not a table")
    target_type = _resolve_type(key)
    if target_type is not None:
        node[parts[-1]] = _coerce_to_type(raw, target_type, key)
    else:
        node[parts[-1]] = raw

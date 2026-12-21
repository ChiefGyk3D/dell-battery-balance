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
"""sysfs and dell-wmi-sysman firmware I/O: reading sensors, writing charge ceilings."""

import os
import time
from pathlib import Path

from dbb.io import MAX_DDV_BYTES, read_regular_file

SYSFS_ROOT = Path(os.environ.get("DBB_SYSFS_ROOT", "/sys"))
PS = SYSFS_ROOT / "class/power_supply"
SYSMAN = SYSFS_ROOT / "class/firmware-attributes/dell-wmi-sysman"
BATS = ("BAT0", "BAT1")
# Written by libexec/dell-battery-balance-cycles (root) from Dell's DDV WMI
# cycle-count call, when the admin enabled it; "BAT0 2" per line.
DDV_CYCLES = None  # resolved per read by _ddv_cycles_path(); tests may set a Path
DDV_CYCLES_MAX_AGE_S = 600

# Slot -> the dell-wmi-sysman attribute names that control it.
SYSMAN_ATTRS = {
    "BAT0": ("PrimaryBattChargeCfg", "CustomChargeStart", "CustomChargeStop"),
    "BAT1": (
        "SliceBattChargeCfg",
        "SliceBattCustomChargeStart",
        "SliceBattCustomChargeStop",
    ),
}

# Firmware clamps: stop is 55-100, start is 50-95, and start must stay below stop.
STOP_MIN, STOP_MAX = 55, 100
START_MIN, START_MAX = 50, 95


# --------------------------------------------------------------------------
# sysfs helpers
# --------------------------------------------------------------------------


def read_str(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None


def read_int(path):
    v = read_str(path)
    if v is None:
        return None
    try:
        return int(v)
    except ValueError:
        return None


def boot_id():
    forced = os.environ.get("DBB_BOOT_ID")
    if forced:
        return forced
    return read_str(Path("/proc/sys/kernel/random/boot_id")) or "unknown"


# --------------------------------------------------------------------------
# measurement
# --------------------------------------------------------------------------


def _ddv_cycles_path():
    """Resolved at read time, like the env overrides around it. Under a fake
    /sys (DBB_SYSFS_ROOT) the real /run file is never read: a test on a
    machine with the helper enabled would otherwise see that machine's packs."""
    if DDV_CYCLES is not None:
        return DDV_CYCLES
    if os.environ.get("DBB_CYCLES_FILE"):
        return Path(os.environ["DBB_CYCLES_FILE"])
    if os.environ.get("DBB_SYSFS_ROOT"):
        return Path(os.environ["DBB_SYSFS_ROOT"]) / "dbb-test-no-ddv-cycles"
    return Path("/run/dell-battery-balance-cycles/cycles")


def ddv_cycles(now=None):
    """Each slot's cycle count as the pack reported it through DDV WMI, or {}
    when the helper is off or its file is stale."""
    path = _ddv_cycles_path()
    try:
        raw = read_regular_file(
            path,
            MAX_DDV_BYTES,
            max_age_s=DDV_CYCLES_MAX_AGE_S,
            now=now,
        )
    except OSError:
        return {}
    if raw is None:
        return {}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {}
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in BATS and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def read_ac_online():
    """Return 1 if any Mains power supply is online, 0 if all Mains supplies
    are readable and offline, or None if unreadable. Falls back to
    PS/AC/online only when no supply declares type == 'Mains'."""
    saw_mains = False
    saw_unreadable = False
    mains_values = []
    try:
        entries = sorted(PS.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if read_str(entry / "type") == "Mains":
            saw_mains = True
            val = read_int(entry / "online")
            if val is None:
                saw_unreadable = True
            else:
                mains_values.append(val)
    if saw_mains:
        if any(v == 1 for v in mains_values):
            return 1
        if saw_unreadable or not mains_values:
            return None
        return 0
    return read_int(PS / "AC" / "online")


def sample_all():
    """One synchronous read of both packs plus AC state."""
    ac = read_ac_online()
    out = {
        "ts": time.time(),
        "boot_id": boot_id(),
        "ac_online": ac,
        "bats": {},
    }
    ddv = ddv_cycles(out["ts"])
    for b in BATS:
        d = PS / b
        if not d.exists() or read_int(d / "present") != 1:
            continue
        out["bats"][b] = {
            "status": read_str(d / "status"),
            "capacity": read_int(d / "capacity"),
            "charge_now_uah": read_int(d / "charge_now"),
            "charge_full_uah": read_int(d / "charge_full"),
            "charge_full_design_uah": read_int(d / "charge_full_design"),
            "voltage_now_uv": read_int(d / "voltage_now"),
            "voltage_min_design_uv": read_int(d / "voltage_min_design"),
            "current_now_ua": read_int(d / "current_now"),
            "temp_dc": read_int(d / "temp"),
            # Identity, when the pack has one: the ePPID comes from
            # dell-wmi-ddv. Kept out of the sample log (CSV_FIELDS).
            "eppid": read_str(d / "eppid"),
            "serial": read_str(d / "serial_number"),
            "model": read_str(d / "model_name"),
            # The pack's own counter. The kernel's cycle_count is a
            # placeholder 0 where the battery only implements ACPI _BIF (the
            # 5430 Rugged); the DDV WMI reading, when enabled, is the pack's.
            "cycle_count": ddv.get(b, read_int(d / "cycle_count")),
            "cycle_source": "ddv" if b in ddv else "sysfs",
        }
    return out


# --------------------------------------------------------------------------
# charge ceiling control
# --------------------------------------------------------------------------


def clamp_band(start, stop):
    stop = max(STOP_MIN, min(STOP_MAX, int(stop)))
    start = max(START_MIN, min(START_MAX, int(start)))
    if start >= stop:
        start = max(START_MIN, stop - 5)
    return start, stop


ADMIN_PW_CLEAR_PREFIX = "failed to clear admin password"


def write_sysman(attr, value, password=None):
    """Write one dell-wmi-sysman attribute. Returns None on success, else why."""
    target = SYSMAN / "attributes" / attr / "current_value"
    if not target.exists():
        return f"{attr}: no such attribute"
    pw_path = (
        SYSMAN / "authentication" / "Admin" / "current_password" if password else None
    )
    err = None
    try:
        if pw_path is not None:
            try:
                pw_path.write_text(password)
            except OSError as e:
                err = f"admin password rejected: {e}"
        if err is None:
            target.write_text(str(value))
    except OSError as e:
        err = f"{attr}: {e}"
    finally:
        if pw_path is not None:
            try:
                pw_path.write_text("")
            except OSError as clear_err:
                msg = f"{ADMIN_PW_CLEAR_PREFIX}: {clear_err}"
                err = f"{err}; {msg}" if err else msg
    return err


def write_powersupply_band(bat, start, stop):
    """Fallback path for BAT0, which dell_laptop exposes directly.

    BAT1 has no charge_control_* files at all, so this only ever helps BAT0.
    """
    d = PS / bat
    e_path, s_path = (
        d / "charge_control_end_threshold",
        d / "charge_control_start_threshold",
    )
    if not e_path.exists():
        return f"{bat}: no charge_control_end_threshold"
    # The kernel validates start < end, so which write order succeeds depends
    # on the values already in place. Try both orders.
    orders = (((e_path, stop), (s_path, start)), ((s_path, start), (e_path, stop)))
    err = None
    for order in orders:
        try:
            for path, value in order:
                path.write_text(str(value))
            return None
        except OSError as e:
            err = e
    return f"{bat}: {err}"


def apply_band(bat, start, stop, password=None, dry_run=True):
    start, stop = clamp_band(start, stop)
    mode_attr, start_attr, stop_attr = SYSMAN_ATTRS[bat]
    if dry_run:
        return f"[dry-run] {bat} -> Custom {start}/{stop}", None

    clear_errs = []

    def _ws(attr, value):
        e = write_sysman(attr, value, password)
        if e and ADMIN_PW_CLEAR_PREFIX in e:
            clear_errs.append(e)
        return e

    # Mode must be Custom before the start/stop values are writable
    # (CustomChargeStart carries [ReadOnlyIfNot:PrimaryBattChargeCfg=Custom]).
    err = _ws(mode_attr, "Custom")
    if err is None:
        # Firmware enforces start < stop on every individual write: when raising
        # start at or above the current stop, write stop first; otherwise write
        # start first, and fall back to the reverse order if the first order fails.
        cur_stop = _to_int_or_none(
            read_str(SYSMAN / "attributes" / stop_attr / "current_value")
        )
        if cur_stop is not None and start >= cur_stop:
            orders = (
                ((stop_attr, stop), (start_attr, start)),
                ((start_attr, start), (stop_attr, stop)),
            )
        else:
            orders = (
                ((start_attr, start), (stop_attr, stop)),
                ((stop_attr, stop), (start_attr, start)),
            )
        for first, second in orders:
            err = _ws(first[0], first[1])
            if err is None:
                err = _ws(second[0], second[1])
            if err is None:
                break

    if err is not None and bat == "BAT0":
        fallback = write_powersupply_band(bat, start, stop)
        if fallback is None:
            if clear_errs:
                return (
                    f"{bat} -> Custom {start}/{stop} (via power_supply)",
                    "; ".join(clear_errs),
                )
            return f"{bat} -> Custom {start}/{stop} (via power_supply)", None
        err = f"{err}; fallback: {fallback}"

    if err is not None:
        return None, err
    if clear_errs:
        return None, "; ".join(clear_errs)
    return f"{bat} -> Custom {start}/{stop}", None


def _to_int_or_none(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def read_applied(bat):
    """Best-effort read-back of what the firmware actually holds."""
    mode_attr, start_attr, stop_attr = SYSMAN_ATTRS[bat]
    out = {}
    for label, attr in (
        ("mode", mode_attr),
        ("start", start_attr),
        ("stop", stop_attr),
    ):
        out[label] = read_str(SYSMAN / "attributes" / attr / "current_value")
    if out["mode"] is None:
        out["charge_types"] = read_str(PS / bat / "charge_types")
        out["start"] = read_str(PS / bat / "charge_control_start_threshold")
        out["stop"] = read_str(PS / bat / "charge_control_end_threshold")
    out["start"] = _to_int_or_none(out["start"])
    out["stop"] = _to_int_or_none(out["stop"])
    return out


def _is_custom_mode(applied):
    mode = applied.get("mode")
    if mode is not None:
        return mode == "Custom"
    charge_types = applied.get("charge_types")
    if not charge_types:
        return False
    return charge_types == "Custom" or "[Custom]" in charge_types.split()


def read_applied_band(slot):
    """(start, stop) as ints from the firmware when Custom mode is active, or
    None if unreadable or not in Custom mode."""
    a = read_applied(slot)
    if not _is_custom_mode(a):
        return None
    try:
        return int(a["start"]), int(a["stop"])
    except (TypeError, ValueError, KeyError):
        return None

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
"""Wear model: cycle counting and calendar-aging stress for each pack."""

from dbb.state import now_iso
from dbb.sysfs import BATS

# A sample gap longer than this is recorded but flagged; the machine was
# probably off or suspended.
GAP_FLAG_SECONDS = 900

# A battery stint at least this long within this window means "still going
# out daily": the on-AC revert trigger does not fire during it (spec §5).
ACTIVE_DAY_STINT_MIN = 30
ACTIVE_DAY_WINDOW_H = 24

# Plausible physical Li-ion pack temperature range (deci-Celsius / Celsius).
# Readings outside this range are treated as ACPI sensor faults rather than
# letting 2**((temp - 25)/10) overflow or poison calendar aging.
TEMP_C_MIN = -20.0
TEMP_C_MAX = 85.0
TEMP_DC_MIN = int(TEMP_C_MIN * 10)
TEMP_DC_MAX = int(TEMP_C_MAX * 10)


def calendar_stress(soc_pct, temp_c):
    """Relative calendar-aging rate versus a 50% SoC / 25 C baseline.

    Heuristic, not a datasheet curve: Li-ion calendar fade rises steeply with
    state of charge and roughly doubles per 10 C (Arrhenius rule of thumb).
    Used only to compare the two packs against each other, so the absolute
    scale does not matter -- both packs are measured the same way.
    """
    soc_clamped = max(0.0, min(100.0, float(soc_pct)))
    temp_clamped = max(TEMP_C_MIN, min(TEMP_C_MAX, float(temp_c)))
    soc_term = 1.0 + 3.0 * max(0.0, (soc_clamped - 50.0) / 50.0) ** 2
    temp_term = 2.0 ** ((temp_clamped - 25.0) / 10.0)
    return soc_term * temp_term


def efc(slot):
    """Equivalent full cycles: cumulative charge out / design capacity."""
    if not slot.get("design_uah"):
        return 0.0
    return slot["discharge_uah"] / slot["design_uah"]


def blank_slot(design_uah):
    return {
        "design_uah": design_uah,
        "discharge_uah": 0.0,  # cumulative charge out -> drives EFC
        "charge_uah": 0.0,  # cumulative charge in, for sanity checks
        "calendar_score": 0.0,  # SoC- and temperature-weighted hours
        "soc_hours": 0.0,  # plain hours observed, for averaging
        "soc_hours_sum": 0.0,  # SoC-weighted hours, for mean SoC
        "seconds_ge_90": 0.0,
        "seconds_observed": 0.0,
        "samples": 0,
        "first_seen": now_iso(),
    }


def _track_ac_run(state, last, s):
    ac = s["ac_online"]
    if ac != 1:
        state["ac_run_start_ts"] = None
        if state.get("battery_run_start_ts") is None:
            state["battery_run_start_ts"] = s["ts"]
        return
    start = state.get("battery_run_start_ts")
    if start is not None:
        if s["ts"] - start >= ACTIVE_DAY_STINT_MIN * 60:
            state["last_battery_stint_end_ts"] = s["ts"]
        state["battery_run_start_ts"] = None
    if last is None or last["ac_online"] != 1 or state.get("ac_run_start_ts") is None:
        # A gap with AC on both sides is still one run: the charger held SoC
        # the whole time, so the pack was floating throughout.
        state["ac_run_start_ts"] = s["ts"]


def integrate(state, s, bench_temp_c=25.0):
    """Fold one sample into the open tenure of each present slot."""
    from dbb import registry  # local import: registry imports wear

    last = state.get("last")
    dt = None
    if last:
        dt = s["ts"] - last["ts"]
        if dt <= 0:
            if dt < 0:
                # Re-anchor `last` on a backward clock jump (e.g. NTP step at
                # boot) without accruing this interval, so future ticks resume
                # immediately instead of stalling until the wall clock catches
                # up to the stale timestamp. Also clamp future run/stint
                # timestamps so on-AC revert and active_day() are not pinned.
                state["last"] = s
                if (
                    state.get("ac_run_start_ts") is not None
                    and state["ac_run_start_ts"] > s["ts"]
                ):
                    state["ac_run_start_ts"] = s["ts"] if s["ac_online"] == 1 else None
                if (
                    state.get("battery_run_start_ts") is not None
                    and state["battery_run_start_ts"] > s["ts"]
                ):
                    state["battery_run_start_ts"] = (
                        s["ts"] if s["ac_online"] != 1 else None
                    )
                if (
                    state.get("last_battery_stint_end_ts") is not None
                    and state["last_battery_stint_end_ts"] > s["ts"]
                ):
                    state["last_battery_stint_end_ts"] = s["ts"]
            return {"counted": False, "reason": "clock went backwards"}

    ids = registry.read_identities(state, s)
    changed_slots = set()
    for b in BATS:
        v = s["bats"].get(b)
        if not v or v.get("present", 1) != 1:
            registry.note_absent(state, b, s["ts"])
            continue
        t, changed = registry.observe(state, b, v, s, dt, fp=ids.get(b))
        if changed:
            changed_slots.add(b)
        else:
            # The tick that trips a change opens a brand-new tenure for an
            # interval that belongs to nobody; counting it as a sample on
            # that tenure would overstate its data before anything accrued.
            t["samples"] += 1
    registry.resolve_identities(state, ids, bench_temp_c)
    registry._ask_deferred(state)
    registry.track_cycles(state, s, last)

    if not last:
        _track_ac_run(state, None, s)
        state["last"] = s
        return {"counted": False, "reason": "first sample"}

    gap = dt > GAP_FLAG_SECONDS
    first_faller = None
    fall_uah = 0

    for b, v in s["bats"].items():
        prev = last["bats"].get(b)
        slot = registry.open_tenure(state, b)
        if slot is None or b in changed_slots:
            continue
        if not prev or prev["charge_now_uah"] is None or v["charge_now_uah"] is None:
            continue

        delta = v["charge_now_uah"] - prev["charge_now_uah"]
        if delta < 0:
            slot["discharge_uah"] += -delta
            if -delta > fall_uah:
                fall_uah, first_faller = -delta, b
        elif delta > 0:
            slot["charge_uah"] += delta

        # Calendar stress and SoC/time tracking accrue whenever we are observing,
        # charging or not. Missing or out-of-range temp_dc skips only the
        # temperature-dependent calendar stress while still tracking SoC/time.
        soc = v["capacity"]
        temp_dc = v["temp_dc"]
        if soc is not None:
            hours = dt / 3600.0
            if gap and not (last["ac_online"] == 1 and s["ac_online"] == 1):
                continue
            prev_soc = prev["capacity"] if prev["capacity"] is not None else soc
            soc_eff = max(
                0.0, min(100.0, float(soc if not gap else (soc + prev_soc) / 2.0))
            )
            if temp_dc is not None and TEMP_DC_MIN <= temp_dc <= TEMP_DC_MAX:
                slot["calendar_score"] += hours * calendar_stress(
                    soc_eff, temp_dc / 10.0
                )
            slot["soc_hours"] += hours
            slot["soc_hours_sum"] += hours * soc_eff
            slot["seconds_observed"] += dt
            if soc_eff >= 90:
                slot["seconds_ge_90"] += dt

    # Which pack does the EC reach for first? Credited once per unplug, to the
    # first pack that falls while the others still hold. Counting every
    # draining interval instead would just re-measure EFC.
    if last["ac_online"] == 1 and s["ac_online"] == 0:
        state["session_open"] = True
        state["session_credited"] = False
        state["sessions"] = state.get("sessions", 0) + 1
    elif s["ac_online"] == 1:
        state["session_open"] = False

    if state.get("session_open") and not state.get("session_credited") and first_faller:
        others_flat = all(
            (s["bats"][o]["charge_now_uah"] - last["bats"][o]["charge_now_uah"]) >= 0
            for o in s["bats"]
            if o != first_faller
            and o in last["bats"]
            and s["bats"][o]["charge_now_uah"] is not None
            and last["bats"][o]["charge_now_uah"] is not None
        )
        if others_flat:
            state.setdefault("discharge_first", {b: 0 for b in BATS})
            state["discharge_first"][first_faller] = (
                state["discharge_first"].get(first_faller, 0) + 1
            )
            state["session_credited"] = True

    _track_ac_run(state, last, s)
    state["last"] = s
    return {"counted": True, "dt": dt, "gap": gap}

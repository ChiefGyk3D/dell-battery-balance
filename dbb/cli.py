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
"""Command-line surface. Every command reads config, state and a sample the same way."""

import argparse
import json
import math
import os
import pwd
import shlex
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dbb import VERSION, metrics, overnight, policy, registry, render
from dbb import apply as apply_mod
from dbb import config as cfg_mod
from dbb.io import sanitize_control
from dbb.state import (
    add_event,
    append_log,
    load_state,
    now_iso,
    prune_sample_logs,
    save_state,
    state_lock,
)
from dbb.sysfs import BATS, sample_all
from dbb.wear import efc, integrate

CONFIGURE_CLASS = {
    "config",
    "profile-create",
    "profile-edit",
    "profile-delete",
    "reset",
    "pack-admin",
}

# Consecutive samples with no battery at all before the open tenures are
# closed. One empty sample is as likely a transient sysfs read failure as a
# real removal; closing on it would force two identity questions on the next
# good tick.
EMPTY_SAMPLES_TO_CLOSE = 2

PROFILE_SUBCOMMANDS = ("list", "show", "set", "create", "edit", "delete", "extend")


def expand_profile_shortcut(argv):
    """`profile <name>` means `profile set <name>`: it is the first thing
    people type, and argparse's "invalid choice" reply taught nobody the
    real spelling. Only the command position is rewritten (after the
    wrappers' `--polkit-class X --` prefix), never a later positional, so a
    pack or profile literally named "profile" is untouched."""
    out = list(argv)
    i = 0
    while i < len(out):
        tok = out[i]
        if tok == "--":
            i += 1
            break
        if tok == "--polkit-class":
            i += 2
            continue
        if tok.startswith("--polkit-class="):
            i += 1
            continue
        break
    if (
        i + 1 < len(out)
        and out[i] == "profile"
        and out[i + 1] not in PROFILE_SUBCOMMANDS
        and not out[i + 1].startswith("-")
    ):
        out.insert(i + 1, "set")
    return out


def _one_off_hours(args):
    """--stay -> 0.0 (no automatic revert this switch); --for/--until ->
    hours; none -> None (the profile's own [revert] table applies)."""
    if getattr(args, "stay", False):
        return 0.0
    try:
        if getattr(args, "for_", None):
            return parse_duration(args.for_)
        if getattr(args, "until", None):
            return parse_until(args.until, time.time())
    except ValueError as e:
        die(f"error: {e}")
    return None


def _require_profile(cfg, name):
    if name not in cfg["profiles"]:
        die(
            f"error: no profile {name!r}. Profiles: {', '.join(sorted(cfg['profiles']))}"
        )


def die(msg, code=1):
    """sys.exit(str) only auto-prints via the default excepthook; our own
    callers (and the test harness) catch SystemExit directly, so the message
    must be written to stderr explicitly."""
    print(msg, file=sys.stderr)
    sys.exit(code)


def parse_duration(text):
    units = {"m": 1 / 60.0, "h": 1.0, "d": 24.0}
    t = text.strip().lower()
    if not t or t[-1] not in units:
        raise ValueError(f"bad duration {text!r}; use e.g. 90m, 8h, 3d")
    hours = float(t[:-1]) * units[t[-1]]
    if not math.isfinite(hours) or hours <= 0:
        raise ValueError(f"bad duration {text!r}; must be positive")
    return hours


def parse_until(text, now_ts):
    """`YYYY-MM-DD` (end of that local day), `YYYY-MM-DD HH:MM` /
    `YYYY-MM-DDTHH:MM`, or `HH:MM` (next occurrence) -> hours from now_ts."""
    t = (text or "").strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d", "%H:%M"):
        try:
            d = time.strptime(t, fmt)
        except ValueError:
            continue
        if fmt == "%H:%M":
            lt = time.localtime(now_ts)
            target = time.mktime(
                (lt.tm_year, lt.tm_mon, lt.tm_mday, d.tm_hour, d.tm_min, 0, 0, 0, -1)
            )
            if target <= now_ts:
                target = time.mktime(
                    (
                        lt.tm_year,
                        lt.tm_mon,
                        lt.tm_mday + 1,
                        d.tm_hour,
                        d.tm_min,
                        0,
                        0,
                        0,
                        -1,
                    )
                )
        else:
            h, m = (23, 59) if fmt == "%Y-%m-%d" else (d.tm_hour, d.tm_min)
            target = time.mktime((d.tm_year, d.tm_mon, d.tm_mday, h, m, 0, 0, 0, -1))
        hours = (target - now_ts) / 3600.0
        if hours <= 0:
            raise ValueError(f"{text!r} is in the past")
        return hours
    raise ValueError(f"bad time {text!r}; use YYYY-MM-DD, 'YYYY-MM-DD HH:MM' or HH:MM")


def load_config_or_snapshot(state):
    try:
        cfg = cfg_mod.load()
    except cfg_mod.ConfigError as e:
        state["config_error"] = str(e)
        if state.get("config_snapshot"):
            return state["config_snapshot"]
        return cfg_mod.default_config()
    state["config_error"] = None
    state["config_snapshot"] = cfg
    return cfg


def _save_config(cfg, state, what, *, allow_replace_broken=False):
    if state.get("config_error") and not allow_replace_broken:
        die(
            f"error: {what}: refusing to overwrite {cfg_mod.CONFIG_FILE} while "
            f"config_error is active ({state['config_error']}); fix it or run 'config apply'"
        )
    try:
        cfg_mod.save(cfg)
    except (cfg_mod.ConfigError, OSError) as e:
        die(f"error: {what}: {e}")
    state["config_snapshot"] = cfg
    state["config_error"] = None


def _apply(cfg, state, sample, res, *, force=False):
    pw = apply_mod.read_password(cfg)
    r = apply_mod.apply_bands(
        res.bands,
        state,
        pw,
        force=force,
        current_boot_id=sample.get("boot_id"),
    )
    if r["mismatch"] and not cfg["general"]["firmware_write_needs_reboot"]:
        cfg["general"]["firmware_write_needs_reboot"] = True
        if state.get("config_error"):
            state["config_snapshot"] = cfg
        else:
            _save_config(cfg, state, "recording firmware mismatch")
    state["policy"] = {
        "ts": now_iso(),
        "profile": res.profile,
        "roles": res.roles,
        "mode": res.profile_type,
    }
    return r


def _write_wakealarm(state):
    """Best effort like metrics: the wake request must never fail a tick."""
    try:
        overnight.write_wakealarm(state)
    except OSError as e:
        print(f"warning: wake request not written: {e}", file=sys.stderr)


def _step_resolve_apply(cfg, state, sample, now=None):
    """Advance the overnight machine, resolve bands for the active profile
    (after any switch the caller made), write them, record the wake request."""
    now = now or time.time()
    overnight.step(cfg, state, sample, now)
    res = policy.resolve(cfg, state, sample, now)
    r = _apply(cfg, state, sample, res)
    _write_wakealarm(state)
    return res, r


def _switch_and_apply(cfg, state, name, reason, one_off_hours=None):
    now = time.time()
    policy.switch_profile(cfg, state, name, now, reason)
    if one_off_hours is not None:
        state["one_off_revert_hours"] = one_off_hours
    _save_config(cfg, state, "switching profile")
    sample = sample_all()
    res, r = _step_resolve_apply(cfg, state, sample, now)
    save_state(state)
    print(
        f"profile -> {name}: "
        + ", ".join(f"{s}={b[0]}/{b[1]}" for s, b in sorted(res.bands.items()))
    )
    for s, e in r["errors"].items():
        print(f"  {s}: {e}", file=sys.stderr)
    return 0 if not r["errors"] else 2


# ----------------------------------------------------------------- commands


def _note_empty_sample(state, sample):
    """Both packs are out, or /sys hiccupped. The first empty sample only
    dates the possible removal; the second closes the tenures at that first
    timestamp and records the empty sample as `last`, so a reinsertion (even
    both packs, swapped) is measured as a fresh "insert" from then rather
    than a discontinuity dated from before removal."""
    since = state.get("absent_since_ts")
    if since is None:
        state["absent_since_ts"] = sample["ts"]
        state["absent_samples"] = 1
        return
    state["absent_samples"] = state.get("absent_samples", 1) + 1
    if state["absent_samples"] < EMPTY_SAMPLES_TO_CLOSE:
        return
    for b in BATS:
        registry.note_absent(state, b, since)
    state["last"] = sample
    state["absent_since_ts"] = None
    state["absent_samples"] = 0


def _note_good_sample(state):
    state["absent_since_ts"] = None
    state["absent_samples"] = 0


def cmd_tick(args):
    state = load_state()
    sample = sample_all()
    if not sample["bats"]:
        _note_empty_sample(state, sample)
        cfg = load_config_or_snapshot(state)
        now = time.time()
        if sample.get("ac_online") != 1:
            overnight.step(cfg, state, sample, now)
        elif all(state.get("slots", {}).get(b) is None for b in BATS):
            ov = overnight.ensure(state)
            if ov.get("phase") != "off":
                add_event(state, "overnight", "no batteries present; overnight off")
                overnight.reset(state)
        _write_wakealarm(state)
        save_state(state)
        _write_metrics(state, sample, cfg)
        return
    _note_good_sample(state)
    cfg = load_config_or_snapshot(state)
    integrate(state, sample, cfg["general"]["bench_temp_c"])
    append_log(sample)
    keep = cfg["general"].get(
        "sample_log_years", cfg_mod.GENERAL_OPTIONAL["sample_log_years"]
    )
    for name in prune_sample_logs(sample["ts"], keep):
        add_event(state, "log", f"removed {name} (keeping {keep} years of samples)")
    now = time.time()
    res = policy.resolve(cfg, state, sample, now)
    reverted = bool(res.revert)
    if reverted:
        policy.switch_profile(
            cfg, state, res.revert["to"], now, f"revert: {res.revert['reason']}"
        )
        if state.get("config_error"):
            state["config_snapshot"] = cfg
        else:
            _save_config(cfg, state, "auto-revert")
    before = (state.get("overnight") or {}).get("phase", "off")
    phase = overnight.step(cfg, state, sample, now)
    res = policy.resolve(
        cfg, state, sample, now
    )  # bands now reflect the overnight phase
    active = cfg["profiles"][cfg["general"]["active_profile"]]
    if policy.revert_soon(active, state, now):
        if state.get("revert_warned_ts") is None:
            state["revert_warned_ts"] = now
            mins = round(policy.revert_eta(active, state, now) * 60)
            add_event(
                state,
                "revert-warning",
                f"{cfg['general']['active_profile']} reverts in about {mins} min; "
                f"'profile extend 24h' keeps it",
            )
    else:
        state["revert_warned_ts"] = None
    if cfg["general"]["auto_balance"] or reverted or phase != "off" or before != "off":
        _apply(cfg, state, sample, res)
    _write_wakealarm(state)
    save_state(state)
    _write_metrics(state, sample, cfg)


def _write_metrics(state, sample, cfg):
    """Best effort, after the state is safe on disk: a full state directory
    or a permissions slip must not turn into a failed tick."""
    try:
        metrics.write_metrics(
            metrics.render_prometheus(render.state_json(state, sample, cfg))
        )
    except OSError as e:
        print(f"warning: metrics not written: {e}", file=sys.stderr)


def cmd_sample(args):
    state = load_state()
    s = sample_all()
    if not s["bats"]:
        _note_empty_sample(state, s)
        save_state(state)
        die("error: no batteries present")
    _note_good_sample(state)
    integrate(state, s, load_config_or_snapshot(state)["general"]["bench_temp_c"])
    save_state(state)
    if not args.no_log:
        append_log(s)


def _view():
    state = load_state()
    cfg = load_config_or_snapshot(state)
    return state, cfg, sample_all()


def cmd_status(args):
    state, cfg, s = _view()
    if args.json:
        print(json.dumps(render.state_json(state, s, cfg), indent=2, sort_keys=True))
    elif args.prometheus:
        print(metrics.render_prometheus(render.state_json(state, s, cfg)), end="")
    else:
        print(render.fmt_status(state, s, cfg))


def _iso_or_dash(ts):
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def cmd_report(args):
    state, cfg, s = _view()
    print(render.fmt_status(state, s, cfg))
    print()
    print("events:")
    for e in state.get("events", [])[-20:]:
        print(f"  {e['ts']}  {e['kind']:9} {e['detail']}")
    print()
    print("firmware read-back:")
    for slot, rec in sorted(state.get("firmware", {}).items()):
        print(
            f"  {slot}: requested={rec['requested']} observed={rec['observed']} at {rec['ts']}"
            + (f"  ERROR {rec['error']}" if rec.get("error") else "")
        )
    print()
    print(
        f"{'tenure':7} {'slot':5} {'pack':5} {'start':20} {'end':20} {'EFC':>6} {'discharged Wh':>14}"
    )
    for t in sorted(state.get("tenures", []), key=lambda x: x["id"], reverse=True):
        pack = t["pack"] or "?"
        start = _iso_or_dash(t.get("start_ts"))
        end = _iso_or_dash(t.get("end_ts"))
        nominal = (s["bats"].get(t["slot"]) or {}).get("voltage_min_design_uv")
        dwh = render.wh(t["discharge_uah"], nominal)
        print(
            f"{t['id']:<7} {t['slot']:5} {pack:5} {start:20} {end:20} {efc(t):>6.2f} {dwh:>14.1f}"
        )


def cmd_balance(args):
    state, cfg, s = _view()
    now = time.time()
    res = policy.resolve(cfg, state, s, now)
    if args.apply:
        if res.revert:
            policy.switch_profile(
                cfg, state, res.revert["to"], now, f"revert: {res.revert['reason']}"
            )
            if state.get("config_error"):
                state["config_snapshot"] = cfg
            else:
                _save_config(cfg, state, "auto-revert")
            overnight.step(cfg, state, s, now)
            res = policy.resolve(cfg, state, s, now)
        print(res.why)
        for slot, b in sorted(res.bands.items()):
            print(f"  {slot} -> {b[0]}/{b[1]}")
        r = _apply(cfg, state, s, res, force=True)
        _write_wakealarm(state)
        save_state(state)
        if r["errors"]:
            die("error: " + "; ".join(f"{k}: {v}" for k, v in r["errors"].items()))
    else:
        print(res.why)
        for slot, b in sorted(res.bands.items()):
            print(f"  [dry-run] {slot} -> {b[0]}/{b[1]}")


def cmd_profile_list(args):
    _state, cfg, _ = _view()
    active = cfg["general"]["active_profile"]
    for name in sorted(cfg["profiles"]):
        p = cfg["profiles"][name]
        mark = "*" if name == active else " "
        print(f"{mark} {name:12} {cfg_mod.profile_type(p):9} {p['label']}")


def cmd_profile_show(args):
    _state, cfg, _ = _view()
    _require_profile(cfg, args.name)
    one = {
        "general": cfg["general"],
        "profiles": {args.name: cfg["profiles"][args.name]},
    }
    text = cfg_mod.emit(one)
    start = text.index(f"[profiles.{args.name}]")
    rest = text[start:]
    nxt = rest.find("\n[profiles.", 1)
    print(rest if nxt == -1 else rest[: nxt + 1], end="")


def cmd_profile_set(args):
    state, cfg, _ = _view()
    _require_profile(cfg, args.name)
    sys.exit(_switch_and_apply(cfg, state, args.name, "cli", _one_off_hours(args)))


def cmd_profile_create(args):
    state, cfg, _ = _view()
    if args.name in cfg["profiles"]:
        die(f"error: profile {args.name!r} exists")
    if args.template:
        builtins = cfg_mod.default_config()["profiles"]
        if args.template not in builtins:
            die(
                f"error: no built-in profile {args.template!r}. Built-ins: {', '.join(sorted(builtins))}"
            )
        src = builtins[args.template]
    else:
        if args.from_ not in cfg["profiles"]:
            die(f"error: no profile {args.from_!r}")
        src = cfg["profiles"][args.from_]
    cfg["profiles"][args.name] = json.loads(json.dumps(src))
    cfg["profiles"][args.name]["label"] = args.name
    _save_config(cfg, state, "creating profile")
    save_state(state)


def cmd_profile_edit(args):
    state, cfg, _ = _view()
    _require_profile(cfg, args.name)
    for kv in args.assignments:
        if "=" not in kv:
            die(f"error: expected key=value, got {kv!r}")
        k, _, v = kv.partition("=")
        try:
            cfg_mod.set_dotted(cfg, f"profiles.{args.name}.{k}", v)
        except cfg_mod.ConfigError as e:
            die(f"error: {e}")
    _save_config(cfg, state, "editing profile")
    save_state(state)


def cmd_profile_delete(args):
    state, cfg, _ = _view()
    if args.name == "daily":
        die("error: daily cannot be deleted")
    if args.name == cfg["general"]["active_profile"]:
        die("error: cannot delete the active profile")
    _require_profile(cfg, args.name)
    refs = sorted(
        n
        for n, p in cfg["profiles"].items()
        if n != args.name and (p.get("revert") or {}).get("to") == args.name
    )
    if refs:
        die(
            f"error: cannot delete {args.name!r}: referenced by revert.to in {', '.join(refs)}"
        )
    del cfg["profiles"][args.name]
    if cfg["general"]["previous_profile"] == args.name:
        cfg["general"]["previous_profile"] = "daily"
    _save_config(cfg, state, "deleting profile")
    save_state(state)


def cmd_profile_extend(args):
    state, cfg, _ = _view()
    try:
        hours = parse_duration(args.duration)
        policy.extend(cfg, state, hours, time.time())
    except (ValueError, policy.PolicyError) as e:
        die(f"error: {e}")
    save_state(state)
    print(f"{cfg['general']['active_profile']}: revert extended by {args.duration}")


def cmd_config_get(args):
    _state, cfg, _ = _view()
    node = cfg
    if args.key:
        for p in args.key.split("."):
            if not isinstance(node, dict) or p not in node:
                die(f"error: no key {args.key!r}")
            node = node[p]
    if args.json:
        print(json.dumps(node, indent=2, sort_keys=True))
    elif not args.key:
        print(cfg_mod.emit(cfg), end="")
    elif isinstance(node, dict):
        print(cfg_mod.emit(node) if "general" in node else json.dumps(node, indent=2))
    else:
        print(node if not isinstance(node, bool) else str(node).lower())


def _load_candidate(args):
    """The file named on the command line, as TOML or (--json) JSON. Never
    falls back to defaults: a missing path must not replace the real config."""
    try:
        if args.json:
            if args.path == "-":
                return cfg_mod.load_json_stream(sys.stdin, name="<stdin>")
            return cfg_mod.load_json(args.path)
        return cfg_mod.load(args.path, must_exist=True)
    except cfg_mod.ConfigError as e:
        die(f"error: {e}")


def cmd_config_set(args):
    state, cfg, _ = _view()
    for kv in args.assignments:
        if "=" not in kv:
            die(f"error: expected key=value, got {kv!r}")
        k, _, v = kv.partition("=")
        try:
            cfg_mod.set_dotted(cfg, k, v)
        except cfg_mod.ConfigError as e:
            die(f"error: {e}")
    _save_config(cfg, state, "config set")
    save_state(state)


def cmd_config_validate(args):
    _load_candidate(args)
    print("ok")


def cmd_config_apply(args):
    # The applied file replaces the whole config -- same strict, full-schema
    # semantics as config.load()/config validate, not a partial overlay.
    state = load_state()
    cfg = _load_candidate(args)
    _save_config(cfg, state, "config apply", allow_replace_broken=True)
    src = (
        "stdin"
        if (args.json and args.path == "-")
        else sanitize_control(Path(args.path).name)
    )
    add_event(state, "config", f"applied from {src}")
    save_state(state)
    print("ok")


def cmd_field(args):
    state, cfg, _ = _view()
    sys.exit(_switch_and_apply(cfg, state, "field", "cli", _one_off_hours(args)))


def cmd_restore(args):
    state, cfg, _ = _view()
    sys.exit(
        _switch_and_apply(cfg, state, cfg["general"]["previous_profile"], "cli restore")
    )


def _require_topoff_profile(cfg):
    prof = cfg["profiles"][cfg["general"]["active_profile"]]
    if not overnight.is_topoff_profile(prof):
        die(
            "error: the active profile is not a conference profile in topoff mode "
            "(profile create defcon --template conference; profile set defcon)",
            2,
        )
    return prof


def _quick(which):
    state, cfg, s = _view()
    prof = _require_topoff_profile(cfg)
    if s["ac_online"] != 1:
        die("error: not on AC; nothing to hold or top off", 2)
    overnight.set_manual(state, which)
    now = time.time()
    _res, r = _step_resolve_apply(cfg, state, s, now)
    save_state(state)
    print(overnight.describe(prof, state, s, now))
    for slot, e in r["errors"].items():
        print(f"  {slot}: {e}", file=sys.stderr)
    sys.exit(0 if not r["errors"] else 2)


def cmd_topoff_now(args):
    _quick("topoff")


def cmd_night(args):
    _quick("night")


def cmd_leave_at(args):
    state, cfg, s = _view()
    prof = _require_topoff_profile(cfg)
    now = time.time()
    if args.when.strip().lower() in ("none", "off", "clear"):
        overnight.set_leave_at(state, None, now)
        add_event(state, "overnight", "leave-at override cleared")
    else:
        try:
            ts = overnight.set_leave_at(state, args.when, now, tomorrow=args.tomorrow)
        except ValueError as e:
            die(f"error: {e}")
        add_event(
            state,
            "overnight",
            f"leaving at {time.strftime('%a %H:%M', time.localtime(ts))}",
        )
    if s["ac_online"] == 1:
        _, r = _step_resolve_apply(cfg, state, s, now)
    else:
        r = {"errors": {}}
    save_state(state)
    print(overnight.describe(prof, state, s, now))
    for slot, e in r["errors"].items():
        print(f"  {slot}: {e}", file=sys.stderr)
    sys.exit(0 if not r["errors"] else 2)


def _registry_op(fn, *a, needs_cfg=False, **kw):
    """Load state, apply a pure registry edit, save. Never samples/integrates:
    these commands only change identity bookkeeping, not wear counters.

    needs_cfg=True also loads config, so `bench_temp_c` (and `now`, for
    ops that need the clock) can be passed to registry ops (assign/same)
    that carry bench calendar-aging forward; the carry itself is bounded
    by the new tenure's start, not by `now`.
    """
    state = load_state()
    if needs_cfg:
        cfg = load_config_or_snapshot(state)
        kw.setdefault("now", time.time())
        kw.setdefault("bench_temp_c", cfg["general"]["bench_temp_c"])
    try:
        fn(state, *a, **kw)
    except registry.RegistryError as e:
        die(f"error: {e}")
    save_state(state)


CHECK_WAIT_MIN, CHECK_WAIT_MAX = 5, 300


def cmd_check(args):
    """Two ticks `--wait` seconds apart, then the pack table: what the timer
    would conclude over its next two runs, now. Two readings, not one,
    because a single reading is never trusted for identity (BAT1 has
    mirrored BAT0 for one sample)."""
    if (
        not math.isfinite(args.wait)
        or not CHECK_WAIT_MIN <= args.wait <= CHECK_WAIT_MAX
    ):
        die(f"error: --wait must be {CHECK_WAIT_MIN}-{CHECK_WAIT_MAX} seconds")
    for i in range(2):
        if i:
            print(f"second reading in {args.wait:g} s ...", file=sys.stderr)
            time.sleep(args.wait)
        try:
            with state_lock():
                cmd_tick(args)
        except (TimeoutError, OSError) as e:
            die(f"error: {e}")
    cmd_pack_list(args)


def cmd_pack_list(args):
    state, cfg, _ = _view()
    now = time.time()
    rows = registry.all_packs(state, now, cfg["general"]["bench_temp_c"])
    if not rows:
        print(
            "no packs registered yet; run 'pack new SLOT NAME' to name the inserted ones"
        )
    for r in rows:
        where = r["in_slot"] or ("retired" if r["retired"] else "bench")
        extra = (
            f"  out {r['bench_hours']:.0f}h at {r['removed_at_soc']}%"
            if (where == "bench" and r["removed_at_soc"] is not None)
            else ""
        )
        fw = "-" if r["firmware_cycles"] is None else r["firmware_cycles"]
        print(
            f"{r['name']:16} EFC {r['efc']:6.2f}  cal {r['calendar_score']:7.1f}  fw {fw!s:>4}  "
            f"id {r['identity']:10}  {where:8}{extra}"
        )
    hint = registry.rotation_hint(
        state,
        cfg["general"]["deadband_efc"],
        now,
        cfg["general"]["bench_temp_c"],
        rows=rows,
    )
    if hint:
        print(
            f"swap in next: {hint['swap_in']} for {hint['replace']} ({hint['behind_by_efc']:.2f} EFC behind)"
        )
    for slot, q in sorted(state.get("pending", {}).items()):
        print(
            f"PENDING {slot}: guess={q['guess']} ({q['reason']}"
            + (f", was {q['previous_pack']}" if q.get("previous_pack") else "")
            + ")"
        )


def cmd_pack_assign(args):
    _registry_op(registry.assign, args.slot, args.name, needs_cfg=True)


def cmd_pack_new(args):
    _registry_op(registry.assign, args.slot, args.name, new=True, needs_cfg=True)


def cmd_pack_same(args):
    _registry_op(registry.same, args.slot, needs_cfg=True)


def cmd_pack_reassign(args):
    _registry_op(registry.reassign, args.tenure_id, args.name)


def cmd_pack_swap(args):
    _registry_op(registry.swap)


def cmd_pack_rename(args):
    _registry_op(registry.rename_pack, args.old, args.new)


def cmd_pack_retire(args):
    _registry_op(registry.retire_pack, args.name)


def cmd_pack_unretire(args):
    _registry_op(registry.unretire_pack, args.name)


def cmd_pack_identity(args):
    if args.action == "show":
        state = load_state()
        for name in args.names:
            p = state["packs"].get(name)
            if p is None:
                die(f"error: unknown pack {name}")
            print(
                f"{name}: {registry.identity_state(p)}"
                + (f"  {p['fingerprint']}" if p.get("fingerprint") else "")
            )
        return

    def each(state, names, action):
        for name in names:
            registry.set_identity(state, name, action)

    _registry_op(each, args.names, args.action)


def cmd_reset(args):
    state = load_state()
    if args.slot:
        registry.close_tenure(state, args.slot, time.time())
        state["last"] = None
        add_event(state, "reset", args.slot)
    elif args.pack:
        if args.pack not in state["packs"]:
            die(f"error: unknown pack {args.pack}")
        where = registry.packs_in_slots(state).get(args.pack)
        if where:
            die(f"error: pack {args.pack} is in {where}; remove it before resetting")
        state["tenures"] = [t for t in state["tenures"] if t["pack"] != args.pack]
        del state["packs"][args.pack]
        for q in state.get("pending", {}).values():
            if q.get("previous_pack") == args.pack:
                q["previous_pack"] = None
                if q.get("guess") == "same":
                    q["guess"] = "unsure"
        for t in state.get("tenures", []):
            dq = t.get("deferred_question")
            if isinstance(dq, dict) and dq.get("previous_pack") == args.pack:
                dq["previous_pack"] = None
                if dq.get("guess") == "same":
                    dq["guess"] = "unsure"
        add_event(state, "reset", f"pack {args.pack} and its tenures deleted")
    else:
        assert (
            args.all
        )  # argparse's mutually-exclusive required group guarantees one of the three
        from dbb.state import new_state

        old_next_event_id = state.get("next_event_id", 1)
        state = new_state()
        # Event ids are never reused (Task 1 interface contract), so a full
        # reset must not restart the sequence at 1 -- the applet's KConfig
        # high-water mark would then skip every subsequent event forever.
        state["next_event_id"] = old_next_event_id
        add_event(state, "reset", "all counters, packs and tenures")
        cfg = load_config_or_snapshot(state)
        save_state(state)
        _write_wakealarm(state)
        _write_metrics(state, sample_all(), cfg)
        return
    save_state(state)


# --------------------------------------------------------------------- main


def build_parser():
    p = argparse.ArgumentParser(
        prog="dell-battery-balance",
        allow_abbrev=False,
        description="Wear tracking and charge-ceiling balancing for a Dell Rugged's packs.",
    )
    p.add_argument("--version", action="version", version=VERSION)
    p.add_argument(
        "--polkit-class", choices=("control", "configure"), help=argparse.SUPPRESS
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser(
        "tick", help="sample, evaluate reverts, apply if auto_balance"
    ).set_defaults(func=cmd_tick, cls="control")
    sp = sub.add_parser(
        "check",
        help="two readings now instead of waiting for the timer, then the pack table",
    )
    sp.add_argument(
        "--wait",
        type=float,
        default=15.0,
        metavar="SECONDS",
        help=f"between the two readings ({CHECK_WAIT_MIN}-{CHECK_WAIT_MAX}, default 15)",
    )
    sp.set_defaults(func=cmd_check, cls="control")
    sp = sub.add_parser("sample", help="one measurement, no policy")
    sp.add_argument("--no-log", action="store_true")
    sp.set_defaults(func=cmd_sample, cls="control")
    sp = sub.add_parser("status", help="wear summary")
    g = sp.add_mutually_exclusive_group()
    g.add_argument(
        "--json",
        action="store_true",
        help="the machine-readable view the applet consumes",
    )
    g.add_argument(
        "--prometheus",
        action="store_true",
        help="Prometheus text format, the same text every tick writes to metrics.prom",
    )
    sp.set_defaults(func=cmd_status, cls="control")
    sub.add_parser("report", help="detailed analysis").set_defaults(
        func=cmd_report, cls="control"
    )
    sp = sub.add_parser("balance", help="resolve and optionally apply")
    sp.add_argument("--apply", action="store_true")
    sp.set_defaults(func=cmd_balance, cls="control")

    pr = sub.add_parser("profile", help="manage profiles").add_subparsers(
        dest="pcmd", required=True
    )
    pr.add_parser("list").set_defaults(func=cmd_profile_list, cls="control")
    sp = pr.add_parser("show")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_profile_show, cls="control")
    sp = pr.add_parser("set")
    sp.add_argument("name")
    g = sp.add_mutually_exclusive_group()
    g.add_argument(
        "--for",
        dest="for_",
        metavar="DURATION",
        help="revert after this long (90m, 8h, 3d), replacing the profile's own triggers for this switch",
    )
    g.add_argument(
        "--until",
        metavar="WHEN",
        help="revert at this local time: YYYY-MM-DD (end of day), 'YYYY-MM-DD HH:MM', or HH:MM (next)",
    )
    g.add_argument(
        "--stay", action="store_true", help="no automatic revert for this switch"
    )
    sp.set_defaults(func=cmd_profile_set, cls="control")
    sp = pr.add_parser("create")
    sp.add_argument("name")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument(
        "--from", dest="from_", metavar="NAME", help="clone an existing profile"
    )
    g.add_argument(
        "--template",
        metavar="BUILTIN",
        help="start from a shipped default (conference, field, ...), even if the installed config lacks it",
    )
    sp.set_defaults(func=cmd_profile_create, cls="profile-create")
    sp = pr.add_parser("edit")
    sp.add_argument("name")
    sp.add_argument("assignments", nargs="+", metavar="key=value")
    sp.set_defaults(func=cmd_profile_edit, cls="profile-edit")
    sp = pr.add_parser("delete")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_profile_delete, cls="profile-delete")
    sp = pr.add_parser("extend")
    sp.add_argument("duration", metavar="DURATION")
    sp.set_defaults(func=cmd_profile_extend, cls="control")

    cf = sub.add_parser("config", help="general settings").add_subparsers(
        dest="ccmd", required=True
    )
    sp = cf.add_parser("get")
    sp.add_argument("key", nargs="?")
    sp.add_argument(
        "--json",
        action="store_true",
        help="print the value as JSON (what the applet's config dialog reads)",
    )
    sp.set_defaults(func=cmd_config_get, cls="control")
    sp = cf.add_parser("set")
    sp.add_argument("assignments", nargs="+", metavar="key=value")
    sp.set_defaults(func=cmd_config_set, cls="config")
    sp = cf.add_parser("validate")
    sp.add_argument(
        "--json", action="store_true", help="the file is JSON with the TOML's shape"
    )
    sp.add_argument("path")
    sp.set_defaults(func=cmd_config_validate, cls="config")
    sp = cf.add_parser("apply")
    sp.add_argument(
        "--json", action="store_true", help="the file is JSON with the TOML's shape"
    )
    sp.add_argument("path")
    sp.set_defaults(func=cmd_config_apply, cls="config")

    pk = sub.add_parser("pack", help="physical pack registry").add_subparsers(
        dest="kcmd", required=True
    )
    pk.add_parser("list").set_defaults(func=cmd_pack_list, cls="control")
    sp = pk.add_parser("assign")
    sp.add_argument("slot", choices=BATS)
    sp.add_argument("name")
    sp.set_defaults(func=cmd_pack_assign, cls="control")
    sp = pk.add_parser("new")
    sp.add_argument("slot", choices=BATS)
    sp.add_argument("name")
    sp.set_defaults(func=cmd_pack_new, cls="control")
    sp = pk.add_parser("same")
    sp.add_argument("slot", choices=BATS)
    sp.set_defaults(func=cmd_pack_same, cls="control")
    sp = pk.add_parser("reassign")
    sp.add_argument("tenure_id", type=int, metavar="tenure-id")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_pack_reassign, cls="pack-admin")
    pk.add_parser(
        "swap", help="exchange the labels of the packs in BAT0 and BAT1"
    ).set_defaults(func=cmd_pack_swap, cls="pack-admin")
    sp = pk.add_parser("rename")
    sp.add_argument("old")
    sp.add_argument("new")
    sp.set_defaults(func=cmd_pack_rename, cls="pack-admin")
    sp = pk.add_parser("retire")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_pack_retire, cls="pack-admin")
    sp = pk.add_parser("unretire")
    sp.add_argument("name")
    sp.set_defaults(func=cmd_pack_unretire, cls="pack-admin")
    sp = pk.add_parser(
        "identity", help="show, forget or disable a pack's read identity"
    )
    sp.add_argument("names", nargs="+", metavar="name")
    sp.add_argument("action", choices=("show", "forget", "unreadable"))
    sp.set_defaults(func=cmd_pack_identity, cls="pack-admin")

    sp = sub.add_parser("field", help="alias: profile set field")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--for", dest="for_", metavar="DURATION")
    g.add_argument("--until", metavar="WHEN")
    g.add_argument("--stay", action="store_true")
    sp.set_defaults(func=cmd_field, cls="control")
    sub.add_parser("restore", help="alias: profile set <previous>").set_defaults(
        func=cmd_restore, cls="control"
    )
    tp = sub.add_parser(
        "topoff", help="conference profile: top off now"
    ).add_subparsers(dest="tcmd", required=True)
    tp.add_parser(
        "now", help="charge both packs to 100% now and stay there until unplugged"
    ).set_defaults(func=cmd_topoff_now, cls="control")
    sub.add_parser(
        "night", help="conference profile: in for the night, start the hold now"
    ).set_defaults(func=cmd_night, cls="control")
    sp = sub.add_parser(
        "leave-at",
        help="conference profile: one-off departure time for the next top-off",
    )
    sp.add_argument("when", metavar="HH:MM|none")
    sp.add_argument(
        "--tomorrow",
        action="store_true",
        help="tomorrow's HH:MM even if today's is still ahead",
    )
    sp.set_defaults(func=cmd_leave_at, cls="control")
    sp = sub.add_parser("reset", help="clear counters")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--slot", choices=BATS)
    g.add_argument("--pack", metavar="NAME")
    g.add_argument("--all", action="store_true")
    sp.set_defaults(func=cmd_reset, cls="reset")
    return p


# ------------------------------------------------------------- elevation

SERVICE_USER = "dell-battery-balance"
LIBEXEC = "/usr/local/libexec"
PKEXEC = "/usr/bin/pkexec"
PRIVATE_TREE_ENV = ("DBB_STATE_DIR", "DBB_CONFIG_DIR", "DBB_SYSFS_ROOT")


def _read_only(args):
    if args.func in (
        cmd_status,
        cmd_report,
        cmd_profile_list,
        cmd_profile_show,
        cmd_config_get,
        cmd_config_validate,
        cmd_pack_list,
    ):
        return True
    if args.func is cmd_balance and not args.apply:
        return True
    return args.func is cmd_pack_identity and args.action == "show"


def _needs_elevation(args):
    """A command that writes, typed by a user who is neither root nor the
    service account, and not already inside a wrapper. Pointing DBB_* at a
    private tree (tests, development) means the caller owns what it writes."""
    if args.polkit_class is not None or _read_only(args):
        return False
    if any(k in os.environ for k in PRIVATE_TREE_ENV) or os.geteuid() == 0:
        return False
    try:
        return pwd.getpwuid(os.geteuid()).pw_name != SERVICE_USER
    except KeyError:
        return True


def _elevate(args, raw):
    """Re-run this exact command through the polkit-gated wrapper its class
    needs; polkit asks for the password. Never returns."""
    wrapper = os.path.join(
        LIBEXEC, "dbb-configure" if args.cls in CONFIGURE_CLASS else "dbb-control"
    )
    cmd = [PKEXEC, "--user", SERVICE_USER, wrapper, *raw]
    if not os.access(PKEXEC, os.X_OK) or not os.access(wrapper, os.X_OK):
        missing = PKEXEC if not os.access(PKEXEC, os.X_OK) else wrapper
        die(
            "error: this command changes state and must run as the service account, "
            f"but {missing} is missing; "
            f"run: sudo dell-battery-balance {shlex.join(raw)}",
            3,
        )
    print(f"asking for authorization: {shlex.join(cmd)}", file=sys.stderr)
    sys.stderr.flush()
    os.execv(PKEXEC, cmd)


def main(argv=None):
    raw = sys.argv[1:] if argv is None else list(argv)
    # argparse silently takes the LAST occurrence of a repeated option, so a
    # caller who can append arguments after the wrapper's fixed prefix (e.g.
    # `dbb-control --polkit-class configure ...`) could otherwise override
    # the class the wrapper set. Refuse outright rather than let the last
    # one win. Stop scanning at a bare "--": that separator is how the
    # wrappers themselves pin the class before user-controlled args begin,
    # and argparse treats anything after it as positional.
    count = 0
    for tok in raw:
        if tok == "--":
            break
        if tok == "--polkit-class" or tok.startswith("--polkit-class="):
            count += 1
    if count > 1:
        print("error: --polkit-class may be given once", file=sys.stderr)
        sys.exit(3)
    args = build_parser().parse_args(expand_profile_shortcut(raw))
    if args.polkit_class == "control" and args.cls in CONFIGURE_CLASS:
        print(
            "error: this command needs the configure action (dbb-configure), not control",
            file=sys.stderr,
        )
        sys.exit(3)
    if _needs_elevation(args):
        _elevate(args, raw)
    if _read_only(args) or args.func is cmd_check:  # check locks per reading
        args.func(args)
        return
    try:
        with state_lock():
            args.func(args)
    except (TimeoutError, OSError) as e:
        die(f"error: {e}")

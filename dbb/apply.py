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
"""Write resolved bands to firmware, only when they differ, and read back."""

import errno
import sys

from dbb.io import MAX_PASSWORD_BYTES, UnsafeFileError, read_regular_file
from dbb.state import add_event, now_iso
from dbb.sysfs import apply_band, boot_id, read_applied_band


def read_password(cfg):
    p = cfg["general"].get("bios_password_file") or ""
    if not p:
        return None
    try:
        raw = read_regular_file(p, MAX_PASSWORD_BYTES, reject_group_other=True)
    except OSError as e:
        if isinstance(e, UnsafeFileError) or e.errno == errno.ELOOP:
            print(f"warning: ignoring bios_password_file {p}: {e}", file=sys.stderr)
        return None
    try:
        return raw.decode("utf-8").strip() or None
    except UnicodeDecodeError:
        print(
            f"warning: ignoring bios_password_file {p}: invalid UTF-8", file=sys.stderr
        )
        return None


def apply_bands(bands, state, password=None, *, force=False, current_boot_id=None):
    result = {"written": [], "skipped": [], "errors": {}, "mismatch": []}
    fw = state.setdefault("firmware", {})
    boot = boot_id() if current_boot_id is None else current_boot_id
    for slot, band in bands.items():
        if band is None:
            continue
        want = [int(band[0]), int(band[1])]
        last = fw.get(slot)
        if (
            not force
            and last
            and last.get("observed") == want
            and not last.get("error")
            and last.get("boot_id") == boot
        ):
            live = read_applied_band(slot)
            if live is not None and list(live) == want:
                result["skipped"].append(slot)
                continue
        _msg, err = apply_band(slot, want[0], want[1], password, dry_run=False)
        observed = read_applied_band(slot)
        rec = {
            "requested": want,
            "observed": list(observed) if observed else None,
            "ts": now_iso(),
            "boot_id": boot,
            "error": err,
        }
        fw[slot] = rec
        if err:
            result["errors"][slot] = err
        else:
            result["written"].append(slot)
        if rec["observed"] != want:
            result["mismatch"].append(slot)
            add_event(
                state,
                "firmware",
                f"{slot}: requested {want} observed {rec['observed']}"
                + (f" ({err})" if err else ""),
            )
    return result

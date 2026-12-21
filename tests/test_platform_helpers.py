"""Platform hardening tests for libexec helpers, launcher, systemd units, and installer/uninstaller.

All tests run strictly against temporary directories and fakes; never touches
/etc, /sys, /var/lib, or live systemd units.
"""

import grp
import json
import os
import pwd
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIBEXEC = ROOT / "libexec"
SYSTEMD = ROOT / "systemd"
LAUNCHER = ROOT / "dell-battery-balance"

GUID = "8A42EA14-4F2A-FD45-6422-0087F7A7E608"
EPPID_X = "CN0XXXXXSLW0000E00AAA01"
EPPID_Y = "CN0XXXXXSLW0000E00ABA01"

FAKE_ACPI_CALL = """#!/bin/sh
set -- $*
key="$3 $4"
while read -r k1 k2 v; do
    [ "$k1 $k2" = "$key" ] && {{ printf '%s' "$v"; exit 0; }}
done < "{table}"
printf 'Error: AE_NOT_FOUND'
"""


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _unit_directives(path: Path) -> list[str]:
    return [
        line.strip()
        for line in _read_text(path).splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    ]


def _unpriv_identity() -> tuple[int, int, str, str]:
    """Return (uid, gid, user_name, group_name) for unprivileged helper tests.

    When the test suite runs inside a root container (euid == 0), drop child
    helpers to `nobody` so the production `id -u == 0` env-override lockout in
    libexec/* stays intact and unweakened.
    """
    if os.geteuid() == 0:
        pw = pwd.getpwnam("nobody")
        gr = grp.getgrgid(pw.pw_gid)
        return pw.pw_uid, pw.pw_gid, pw.pw_name, gr.gr_name
    uid = os.getuid()
    gid = os.getgid()
    return uid, gid, pwd.getpwuid(uid).pw_name, grp.getgrgid(gid).gr_name


def _prepare_unpriv_kwargs(root_dir: str) -> dict:
    """Ensure root_dir is owned by the unprivileged test user when running as root."""
    if os.geteuid() != 0:
        return {}
    uid, gid, _, _ = _unpriv_identity()
    os.chmod(root_dir, 0o700)
    os.chown(root_dir, uid, gid, follow_symlinks=False)
    for cur, dirs, files in os.walk(root_dir):
        os.chown(cur, uid, gid, follow_symlinks=False)
        for name in dirs:
            os.chown(os.path.join(cur, name), uid, gid, follow_symlinks=False)
        for name in files:
            os.chown(os.path.join(cur, name), uid, gid, follow_symlinks=False)
    return {"user": uid, "group": gid, "extra_groups": []}


class GrantHelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.sysman = d / "sysman"
        self.attrs = self.sysman / "attributes"
        for attr in (
            "PrimaryBattChargeCfg",
            "CustomChargeStart",
            "CustomChargeStop",
            "SliceBattChargeCfg",
            "SliceBattCustomChargeStart",
            "SliceBattCustomChargeStop",
        ):
            p = self.attrs / attr / "current_value"
            p.parent.mkdir(parents=True)
            p.write_text("0\n", encoding="utf-8")
            p.chmod(0o600)
        self.pw = self.sysman / "authentication" / "Admin" / "current_password"
        self.pw.parent.mkdir(parents=True)
        self.pw.write_text("", encoding="utf-8")
        self.pw.chmod(0o600)

        self.ps = d / "power_supply"
        bat0 = self.ps / "BAT0"
        bat0.mkdir(parents=True)
        for name in ("charge_control_start_threshold", "charge_control_end_threshold"):
            f = bat0 / name
            f.write_text("80\n", encoding="utf-8")
            f.chmod(0o600)

        self.config = d / "config.toml"
        self.admin_config = d / "admin.toml"
        _, _, self.user_name, self.group_name = _unpriv_identity()
        self.env = dict(
            os.environ,
            DBB_GRANT_GROUP=self.group_name,
            DBB_REVOKE_OWNER=f"{self.user_name}:{self.group_name}",
            DBB_SYSMAN_ROOT=str(self.sysman),
            DBB_PS_ROOT=str(self.ps),
            DBB_CONFIG_FILE=str(self.config),
            DBB_ADMIN_CONFIG=str(self.admin_config),
        )

    def tearDown(self):
        self.tmp.cleanup()

    def run_grant(self, env=None):
        return subprocess.run(
            ["sh", str(LIBEXEC / "dell-battery-balance-grant")],
            env=env if env is not None else self.env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            **_prepare_unpriv_kwargs(self.tmp.name),
        )

    def test_grants_expected_modes_and_revokes_password_when_unset(self):
        self.pw.chmod(0o620)
        self.config.write_text('[general]\nbios_password_file = ""\n', encoding="utf-8")
        r = self.run_grant()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            stat.S_IMODE(
                (self.attrs / "PrimaryBattChargeCfg" / "current_value").stat().st_mode
            ),
            0o660,
        )
        self.assertEqual(
            stat.S_IMODE(
                (self.ps / "BAT0" / "charge_control_start_threshold").stat().st_mode
            ),
            0o664,
        )
        self.assertEqual(stat.S_IMODE(self.pw.stat().st_mode), 0o600)

    def test_grants_and_then_revokes_admin_password(self):
        self.admin_config.write_text(
            "[admin]\nbios_password_grant = true\n", encoding="utf-8"
        )
        self.admin_config.chmod(0o600)
        self.config.write_text(
            '[general]\nbios_password_file = "/etc/dell-battery-balance/bios.pw"\n',
            encoding="utf-8",
        )
        r = self.run_grant()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(stat.S_IMODE(self.pw.stat().st_mode), 0o620)

        self.config.write_text('[general]\nbios_password_file = ""\n', encoding="utf-8")
        r = self.run_grant()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(stat.S_IMODE(self.pw.stat().st_mode), 0o600)

    def test_refuses_password_grant_without_root_admin_policy(self):
        self.pw.chmod(0o620)
        self.config.write_text(
            '[general]\nbios_password_file = "/etc/dell-battery-balance/bios.pw"\n',
            encoding="utf-8",
        )
        r = self.run_grant()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(stat.S_IMODE(self.pw.stat().st_mode), 0o600)

        self.admin_config.write_text(
            "[admin]\nbios_password_grant = false\n", encoding="utf-8"
        )
        self.admin_config.chmod(0o600)
        self.pw.chmod(0o620)
        r = self.run_grant()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(stat.S_IMODE(self.pw.stat().st_mode), 0o600)

    def test_refuses_group_writable_and_symlink_admin_policy(self):
        self.config.write_text(
            '[general]\nbios_password_file = "/etc/dell-battery-balance/bios.pw"\n',
            encoding="utf-8",
        )
        self.admin_config.write_text(
            "[admin]\nbios_password_grant = true\n", encoding="utf-8"
        )
        self.admin_config.chmod(0o664)
        self.pw.chmod(0o620)
        r = self.run_grant()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("group/world-writable", r.stderr)
        self.assertEqual(stat.S_IMODE(self.pw.stat().st_mode), 0o600)

        self.admin_config.unlink()
        real_admin = Path(self.tmp.name) / "real-admin.toml"
        real_admin.write_text("[admin]\nbios_password_grant = true\n", encoding="utf-8")
        real_admin.chmod(0o600)
        self.admin_config.symlink_to(real_admin)
        self.pw.chmod(0o620)
        r = self.run_grant()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stderr)
        self.assertEqual(stat.S_IMODE(self.pw.stat().st_mode), 0o600)

    def test_toml_parser_ignores_bios_password_outside_general_section(self):
        self.admin_config.write_text(
            "[admin]\nbios_password_grant = true\n", encoding="utf-8"
        )
        self.admin_config.chmod(0o600)
        self.pw.chmod(0o620)
        self.config.write_text(
            '[general]\nbios_password_file = ""\n\n[profiles.daily]\nbios_password_file = "/etc/pw"\n',
            encoding="utf-8",
        )
        r = self.run_grant()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(stat.S_IMODE(self.pw.stat().st_mode), 0o600)

    def test_refuses_symlink_config_and_revokes_password(self):
        self.pw.chmod(0o620)
        real_cfg = Path(self.tmp.name) / "real.toml"
        real_cfg.write_text(
            '[general]\nbios_password_file = "/etc/pw"\n', encoding="utf-8"
        )
        self.config.symlink_to(real_cfg)

        r = self.run_grant()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stderr)
        self.assertEqual(stat.S_IMODE(self.pw.stat().st_mode), 0o600)

    def test_refuses_fifo_config_without_hanging(self):
        self.pw.chmod(0o620)
        os.mkfifo(self.config)
        r = self.run_grant()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("non-regular", r.stderr)
        self.assertEqual(stat.S_IMODE(self.pw.stat().st_mode), 0o600)

    def test_refuses_symlink_on_sysfs_target(self):
        victim = Path(self.tmp.name) / "victim"
        victim.write_text("keep\n", encoding="utf-8")
        victim.chmod(0o600)
        target = self.attrs / "PrimaryBattChargeCfg" / "current_value"
        target.unlink()
        target.symlink_to(victim)

        r = self.run_grant()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stderr)
        self.assertEqual(stat.S_IMODE(victim.stat().st_mode), 0o600)

    def test_surfaces_chgrp_failure_with_nonzero_exit(self):
        bad_env = dict(self.env, DBB_GRANT_GROUP="dbb-nonexistent-group-999999")
        r = self.run_grant(env=bad_env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("chgrp", r.stderr)

    def test_malformed_config_toml_revokes_password_and_exits_nonzero(self):
        self.admin_config.write_text(
            "[admin]\nbios_password_grant = true\n", encoding="utf-8"
        )
        self.admin_config.chmod(0o600)
        self.pw.chmod(0o620)
        self.config.write_text("[general\nbroken = true\n", encoding="utf-8")

        r = self.run_grant()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unparseable", r.stderr)
        self.assertEqual(stat.S_IMODE(self.pw.stat().st_mode), 0o600)

    def test_root_uid_ignores_dbb_env_overrides(self):
        if os.geteuid() != 0:
            self.skipTest("requires uid 0 (root container)")
        self.admin_config.write_text(
            "[admin]\nbios_password_grant = true\n", encoding="utf-8"
        )
        self.admin_config.chmod(0o600)
        self.config.write_text(
            '[general]\nbios_password_file = "/etc/dell-battery-balance/bios.pw"\n',
            encoding="utf-8",
        )
        subprocess.run(
            ["sh", str(LIBEXEC / "dell-battery-balance-grant")],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        # Under uid 0, DBB_SYSMAN_ROOT/DBB_PS_ROOT are ignored so temp files stay 0600.
        self.assertEqual(
            stat.S_IMODE(
                (self.attrs / "PrimaryBattChargeCfg" / "current_value").stat().st_mode
            ),
            0o600,
        )
        self.assertEqual(stat.S_IMODE(self.pw.stat().st_mode), 0o600)

    def test_script_pins_path_lc_all_and_locks_env_for_root(self):
        text = _read_text(LIBEXEC / "dell-battery-balance-grant")
        self.assertIn("PATH=/usr/sbin:/usr/bin:/sbin:/bin", text)
        self.assertIn("LC_ALL=C", text)
        self.assertIn('if [ "$(id -u)" -eq 0 ]; then', text)
        self.assertIn("ADMIN_CONFIG=/etc/dell-battery-balance-admin.toml", text)
        self.assertIn("st.st_uid != 0", text)
        self.assertIn("0o022", text)
        self.assertNotIn(
            "The only code in dell-battery-balance that runs as root", text
        )


class WakeHelperHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.state = d / "state"
        self.state.mkdir()
        self.mark_dir = d / "wake-mark"
        self.mark_dir.mkdir()
        self.rtc = d / "wakealarm"
        self.rtc.write_text("", encoding="utf-8")
        self.lid = d / "lid" / "LID0" / "state"
        self.lid.parent.mkdir(parents=True)
        self.config = d / "config.toml"
        self.admin_config = d / "admin.toml"
        self.suspended = d / "suspended"
        self.env = dict(
            os.environ,
            DBB_STATE_DIR=str(self.state),
            DBB_MARK_DIR=str(self.mark_dir),
            DBB_RTC_PATH=str(self.rtc),
            DBB_LID_GLOB=str(d / "lid" / "*" / "state"),
            DBB_CONFIG_FILE=str(self.config),
            DBB_ADMIN_CONFIG=str(self.admin_config),
            DBB_SUSPEND_CMD=f"touch {self.suspended}",
        )
        self.now = int(time.time())

    def tearDown(self):
        self.tmp.cleanup()

    def run_wake(self, env=None):
        return subprocess.run(
            ["sh", str(LIBEXEC / "dell-battery-balance-wake")],
            env=env if env is not None else self.env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            **_prepare_unpriv_kwargs(self.tmp.name),
        )

    def test_reprograms_when_live_rtc_cleared_or_mismatched(self):
        want = self.now + 3600
        (self.state / "wakealarm").write_text(f"{want}\n", encoding="utf-8")
        r = self.run_wake()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.rtc.read_text(encoding="utf-8").strip(), str(want))

        for drifted in ("", "0", str(want - 120)):
            with self.subTest(drifted=drifted):
                self.rtc.write_text(drifted, encoding="utf-8")
                r = self.run_wake()
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(
                    self.rtc.read_text(encoding="utf-8").strip(), str(want)
                )

    def test_refuses_symlink_wakealarm_request(self):
        want = self.now + 3600
        victim = Path(self.tmp.name) / "external-req"
        victim.write_text(f"{want}\n", encoding="utf-8")
        (self.state / "wakealarm").symlink_to(victim)

        r = self.run_wake()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stderr)
        self.assertEqual(self.rtc.read_text(encoding="utf-8").strip(), "")
        self.assertFalse((self.mark_dir / "wakealarm.set").exists())

    def test_refuses_fifo_wakealarm_request_without_hanging(self):
        os.mkfifo(self.state / "wakealarm")
        r = self.run_wake()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("non-regular", r.stderr)

    def test_refuses_symlink_mark_dir_before_touching_rtc(self):
        want = self.now + 3600
        (self.state / "wakealarm").write_text(f"{want}\n", encoding="utf-8")
        target_dir = Path(self.tmp.name) / "real-dir"
        target_dir.mkdir()
        link_dir = Path(self.tmp.name) / "mark-link"
        link_dir.symlink_to(target_dir)

        env = dict(self.env, DBB_MARK_DIR=str(link_dir))
        r = self.run_wake(env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stderr)
        self.assertEqual(self.rtc.read_text(encoding="utf-8").strip(), "")
        self.assertEqual(list(target_dir.iterdir()), [])

    def test_unwritable_mark_dir_fails_before_touching_rtc(self):
        want = self.now + 3600
        (self.state / "wakealarm").write_text(f"{want}\n", encoding="utf-8")
        ro_dir = Path(self.tmp.name) / "ro-mark-dir"
        ro_dir.mkdir()
        ro_dir.chmod(0o500)
        try:
            env = dict(self.env, DBB_MARK_DIR=str(ro_dir))
            r = self.run_wake(env=env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("cannot create marker temp file", r.stderr)
            self.assertEqual(self.rtc.read_text(encoding="utf-8").strip(), "")
            self.assertEqual(list(ro_dir.iterdir()), [])
        finally:
            ro_dir.chmod(0o700)

    def test_clear_preserves_foreign_live_rtc_alarm_and_clears_matching(self):
        ours = self.now + 3600
        foreign = self.now + 7200
        mark = self.mark_dir / "wakealarm.set"
        mark.write_text(f"{ours}\n", encoding="utf-8")
        (self.state / "wakealarm").write_text("", encoding="utf-8")
        self.rtc.write_text(f"{foreign}\n", encoding="utf-8")

        r = self.run_wake()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("differs from marker", r.stderr)
        self.assertEqual(self.rtc.read_text(encoding="utf-8").strip(), str(foreign))
        self.assertFalse(mark.exists())

        # When live RTC matches our marker, clearing writes 0 and removes marker.
        mark.write_text(f"{ours}\n", encoding="utf-8")
        self.rtc.write_text(f"{ours}\n", encoding="utf-8")
        r = self.run_wake()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.rtc.read_text(encoding="utf-8").strip(), "0")
        self.assertFalse(mark.exists())

    def test_unreadable_rtc_on_clear_retains_marker_and_leaves_rtc_untouched(self):
        ours = self.now + 3600
        foreign = self.now + 7200
        mark = self.mark_dir / "wakealarm.set"
        for mode in (0o200, 0o000):
            with self.subTest(mode=oct(mode)):
                mark.write_text(f"{ours}\n", encoding="utf-8")
                (self.state / "wakealarm").write_text("", encoding="utf-8")
                self.rtc.chmod(0o600)
                self.rtc.write_text(f"{foreign}\n", encoding="utf-8")
                self.rtc.chmod(mode)
                try:
                    r = self.run_wake()
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn("cannot clear", r.stderr)
                    self.assertTrue(mark.exists())
                    self.assertEqual(
                        mark.read_text(encoding="utf-8").strip(), str(ours)
                    )
                finally:
                    self.rtc.chmod(0o600)
                # Write-only 0o200 must NOT have been overwritten with "0".
                self.assertEqual(
                    self.rtc.read_text(encoding="utf-8").strip(), str(foreign)
                )

    def test_root_uid_ignores_dbb_env_overrides(self):
        if os.geteuid() != 0:
            self.skipTest("requires uid 0 (root container)")
        want = self.now + 3600
        (self.state / "wakealarm").write_text(f"{want}\n", encoding="utf-8")
        (self.mark_dir / "wakealarm.set").write_text(
            f"{self.now - 60}\n", encoding="utf-8"
        )
        self.lid.write_text("state:      closed\n", encoding="utf-8")
        subprocess.run(
            ["sh", str(LIBEXEC / "dell-battery-balance-wake")],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(self.rtc.read_text(encoding="utf-8").strip(), "")
        self.assertFalse(self.suspended.exists())

    def test_huge_digit_request_does_not_error_or_program(self):
        (self.state / "wakealarm").write_text("9" * 30 + "\n", encoding="utf-8")
        r = self.run_wake()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        self.assertEqual(self.rtc.read_text(encoding="utf-8").strip(), "")
        self.assertFalse((self.mark_dir / "wakealarm.set").exists())

    def test_unwritable_rtc_on_clear_retains_marker_and_exits_nonzero(self):
        future = self.now + 3600
        mark = self.mark_dir / "wakealarm.set"
        mark.write_text(f"{future}\n", encoding="utf-8")
        (self.state / "wakealarm").write_text("", encoding="utf-8")
        self.rtc.write_text(f"{future}\n", encoding="utf-8")
        self.rtc.chmod(0o400)
        try:
            r = self.run_wake()
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("cannot clear", r.stderr)
            self.assertTrue(mark.exists())
            self.assertEqual(mark.read_text(encoding="utf-8").strip(), str(future))
        finally:
            self.rtc.chmod(0o600)

        r = self.run_wake()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.rtc.read_text(encoding="utf-8").strip(), "0")
        self.assertFalse(mark.exists())

    def test_admin_policy_overrides_resuspend_and_fails_closed_when_unsafe(self):
        self.lid.write_text("state:      closed\n", encoding="utf-8")
        self.admin_config.write_text(
            "[admin]\ntopoff_resuspend = false\n", encoding="utf-8"
        )
        self.admin_config.chmod(0o600)

        # Even when config.toml allows resuspend, admin policy false wins.
        self.config.write_text("[general]\ntopoff_resuspend = true\n", encoding="utf-8")
        (self.mark_dir / "wakealarm.set").write_text(
            f"{self.now - 60}\n", encoding="utf-8"
        )
        (self.state / "wakealarm").write_text("", encoding="utf-8")
        r = self.run_wake()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.suspended.exists())

        # Even when config.toml is deleted, admin policy false still wins.
        self.config.unlink()
        (self.mark_dir / "wakealarm.set").write_text(
            f"{self.now - 60}\n", encoding="utf-8"
        )
        r = self.run_wake()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(self.suspended.exists())

        # Group-writable admin policy fails closed (refuses resuspend).
        self.admin_config.write_text(
            "[admin]\ntopoff_resuspend = true\n", encoding="utf-8"
        )
        self.admin_config.chmod(0o664)
        (self.mark_dir / "wakealarm.set").write_text(
            f"{self.now - 60}\n", encoding="utf-8"
        )
        r = self.run_wake()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("group/world-writable", r.stderr)
        self.assertFalse(self.suspended.exists())

    def test_atomic_marker_write_leaves_no_tempfiles_and_sets_mode(self):
        want = self.now + 3600
        (self.state / "wakealarm").write_text(f"{want}\n", encoding="utf-8")
        r = self.run_wake()
        self.assertEqual(r.returncode, 0, r.stderr)

        entries = sorted(p.name for p in self.mark_dir.iterdir())
        self.assertEqual(entries, ["wakealarm.set"])
        mark = self.mark_dir / "wakealarm.set"
        self.assertEqual(stat.S_IMODE(mark.stat().st_mode), 0o644)
        self.assertEqual(mark.read_text(encoding="utf-8").strip(), str(want))

    def test_refuses_resuspend_when_config_is_symlink(self):
        (self.mark_dir / "wakealarm.set").write_text(
            f"{self.now - 60}\n", encoding="utf-8"
        )
        (self.state / "wakealarm").write_text("", encoding="utf-8")
        self.lid.write_text("state:      closed\n", encoding="utf-8")
        real_cfg = Path(self.tmp.name) / "real.toml"
        real_cfg.write_text("[general]\ntopoff_resuspend = true\n", encoding="utf-8")
        self.config.symlink_to(real_cfg)

        r = self.run_wake()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("symlink", r.stderr)
        self.assertFalse(self.suspended.exists())

    def test_script_hardening_invariants(self):
        text = _read_text(LIBEXEC / "dell-battery-balance-wake")
        self.assertIn("PATH=/usr/sbin:/usr/bin:/sbin:/bin", text)
        self.assertIn("LC_ALL=C", text)
        self.assertIn('if [ "$(id -u)" -eq 0 ]; then', text)
        self.assertIn("ADMIN_CONFIG=/etc/dell-battery-balance-admin.toml", text)
        self.assertIn("fail_closed_missing=(os.geteuid() == 0)", text)
        self.assertIn("st.st_uid != 0", text)
        self.assertIn("0o022", text)
        self.assertNotIn("mkdir -p -m", text)
        self.assertNotIn("The second and last piece of root code", text)


class CyclesHelperHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.sys = d / "sys"
        plat = self.sys / "devices" / "platform" / "PNP0C14:07"
        dev = plat / "wmi_bus" / "wmi_bus-PNP0C14:07" / f"{GUID}-25"
        dev.mkdir(parents=True)
        (dev / "object_id").write_text("DV\n", encoding="utf-8")
        (plat / "firmware_node").mkdir()
        (plat / "firmware_node" / "path").write_text("\\_SB_.AMWV\n", encoding="utf-8")
        (self.sys / "bus" / "wmi" / "devices").mkdir(parents=True)
        (self.sys / "bus" / "wmi" / "devices" / f"{GUID}-25").symlink_to(dev)
        for bat, eppid in (("BAT0", EPPID_X), ("BAT1", EPPID_Y)):
            (self.sys / "class" / "power_supply" / bat).mkdir(parents=True)
            (self.sys / "class" / "power_supply" / bat / "eppid").write_text(
                f"{eppid}\n", encoding="utf-8"
            )
        self.table = d / "table"
        self.table.write_text(
            f'0x0D b010000 "{EPPID_X}"\n'
            f"0x0C b010000 0x4\n"
            f'0x0D b020000 "{EPPID_Y}"\n'
            f"0x0C b020000 0x5\n",
            encoding="utf-8",
        )
        self.call = d / "acpi_call"
        self.call.write_text(FAKE_ACPI_CALL.format(table=self.table), encoding="utf-8")
        self.call.chmod(0o700)
        self.out = d / "run"
        self.env = dict(
            os.environ,
            DBB_SYSFS_ROOT=str(self.sys),
            DBB_CYCLES_DIR=str(self.out),
            DBB_ACPI_CALL_CMD=str(self.call),
            DBB_ACPI_CALL=str(d / "no-proc-call"),
        )

    def tearDown(self):
        self.tmp.cleanup()

    def run_cycles(self, env=None):
        return subprocess.run(
            ["sh", str(LIBEXEC / "dell-battery-balance-cycles")],
            env=env if env is not None else self.env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            **_prepare_unpriv_kwargs(self.tmp.name),
        )

    def test_root_uid_ignores_dbb_env_overrides(self):
        if os.geteuid() != 0:
            self.skipTest("requires uid 0 (root container)")
        subprocess.run(
            ["sh", str(LIBEXEC / "dell-battery-balance-cycles")],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertFalse((self.out / "cycles").exists())

    def test_refuses_symlink_out_dir_before_mkdir(self):
        target_dir = Path(self.tmp.name) / "target"
        target_dir.mkdir()
        self.out.symlink_to(target_dir)

        r = self.run_cycles()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stderr)
        self.assertEqual(list(target_dir.iterdir()), [])

    def test_refuses_symlink_lock_file(self):
        self.out.mkdir()
        victim = Path(self.tmp.name) / "victim-lock"
        victim.write_text("keep", encoding="utf-8")
        (self.out / ".lock").symlink_to(victim)

        r = self.run_cycles()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("symlink", r.stderr)
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep")

    def test_atomic_output_replaces_symlink_and_cleans_tempfiles(self):
        self.out.mkdir()
        victim = Path(self.tmp.name) / "victim-cycles"
        victim.write_text("do-not-touch", encoding="utf-8")
        (self.out / "cycles").symlink_to(victim)

        r = self.run_cycles()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-touch")
        cycles = self.out / "cycles"
        self.assertFalse(cycles.is_symlink())
        self.assertEqual(cycles.read_text(encoding="utf-8"), "BAT0 4\nBAT1 5\n")
        self.assertEqual(stat.S_IMODE(cycles.stat().st_mode), 0o644)
        self.assertEqual(
            sorted(p.name for p in self.out.iterdir()), [".lock", "cycles"]
        )

    def test_script_hardening_invariants(self):
        text = _read_text(LIBEXEC / "dell-battery-balance-cycles")
        self.assertIn("PATH=/usr/sbin:/usr/bin:/sbin:/bin", text)
        self.assertIn("LC_ALL=C", text)
        self.assertIn('if [ "$(id -u)" -eq 0 ]; then', text)
        self.assertIn("flock -w 15 9", text)
        self.assertIn("mktemp", text)


class PolkitWrappersAndLauncherTests(unittest.TestCase):
    def test_wrappers_unset_cycles_file_pin_path_and_use_python_isolated(self):
        for name, cls in (("dbb-control", "control"), ("dbb-configure", "configure")):
            with self.subTest(wrapper=name):
                text = _read_text(LIBEXEC / name)
                self.assertIn("PATH=/usr/sbin:/usr/bin:/sbin:/bin", text)
                self.assertIn("LC_ALL=C", text)
                self.assertIn("export PATH LC_ALL", text)
                self.assertIn("DBB_CYCLES_FILE", text)
                self.assertIn(
                    f'exec /usr/bin/python3 -I /usr/local/bin/dell-battery-balance --polkit-class {cls} -- "$@"',
                    text,
                )

    def test_wrappers_runtime_scrub_environment_and_forward_args(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            probe = d / "probe.py"
            probe.write_text(
                "import json, os, sys\n"
                "print(json.dumps({'argv': sys.argv[1:], 'env': dict(os.environ)}))\n",
                encoding="utf-8",
            )
            probe.chmod(0o700)

            for name, cls in (
                ("dbb-control", "control"),
                ("dbb-configure", "configure"),
            ):
                with self.subTest(wrapper=name):
                    src = _read_text(LIBEXEC / name)
                    self.assertIn("/usr/local/bin/dell-battery-balance", src)
                    copy = d / name
                    copy.write_text(
                        src.replace("/usr/local/bin/dell-battery-balance", str(probe)),
                        encoding="utf-8",
                    )
                    copy.chmod(0o700)
                    dirty_env = dict(
                        os.environ,
                        PATH="/tmp/evil-bin:/usr/bin",
                        LC_ALL="fr_FR.UTF-8",
                        DBB_SYSFS_ROOT="/tmp/evil-sys",
                        DBB_CONFIG_DIR="/tmp/evil-cfg",
                        DBB_STATE_DIR="/tmp/evil-state",
                        DBB_BOOT_ID="evil-boot",
                        DBB_CYCLES_FILE="/tmp/evil-cycles",
                    )
                    r = subprocess.run(
                        ["sh", str(copy), "profile", "set", "travel"],
                        env=dirty_env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    self.assertEqual(r.returncode, 0, r.stderr)
                    payload = json.loads(r.stdout)
                    self.assertEqual(
                        payload["argv"],
                        ["--polkit-class", cls, "--", "profile", "set", "travel"],
                    )
                    self.assertEqual(
                        payload["env"]["PATH"], "/usr/sbin:/usr/bin:/sbin:/bin"
                    )
                    self.assertEqual(payload["env"]["LC_ALL"], "C")
                    for forbidden in (
                        "DBB_SYSFS_ROOT",
                        "DBB_CONFIG_DIR",
                        "DBB_STATE_DIR",
                        "DBB_BOOT_ID",
                        "DBB_CYCLES_FILE",
                    ):
                        self.assertNotIn(forbidden, payload["env"])

    def test_launcher_uses_isolated_python_and_ignores_pythonpath(self):
        first_line = _read_text(LAUNCHER).splitlines()[0]
        self.assertEqual(first_line, "#!/usr/bin/python3 -I")

        with tempfile.TemporaryDirectory() as td:
            evil = Path(td) / "evil"
            (evil / "dbb").mkdir(parents=True)
            (evil / "dbb" / "__init__.py").write_text(
                'raise RuntimeError("trojan dbb imported")\n', encoding="utf-8"
            )
            env = dict(os.environ, PYTHONPATH=str(evil))
            r = subprocess.run(
                [str(LAUNCHER), "--help"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("trojan dbb imported", r.stderr)


class SystemdAndInstallerTests(unittest.TestCase):
    def test_resume_unit_exists_and_triggers_tick_non_blocking(self):
        resume = SYSTEMD / "dell-battery-balance-resume.service"
        self.assertTrue(resume.is_file())
        dirs = _unit_directives(resume)
        self.assertIn("After=suspend.target", dirs)
        self.assertIn("WantedBy=suspend.target", dirs)
        self.assertIn("Type=oneshot", dirs)
        self.assertIn(
            "ExecStart=/usr/bin/systemctl --no-block start dell-battery-balance.service",
            dirs,
        )
        self.assertIn("ConditionPathExists=|/sys/class/power_supply/BAT0", dirs)
        self.assertIn("ConditionPathExists=|/sys/class/power_supply/BAT1", dirs)

    def test_service_units_have_or_conditions_wake_post_and_hardening(self):
        required = (
            "ConditionPathExists=|/sys/class/power_supply/BAT0",
            "ConditionPathExists=|/sys/class/power_supply/BAT1",
            "ExecStartPost=+/usr/local/libexec/dell-battery-balance-wake",
            "TimeoutStartSec=180s",
            "ReadWritePaths=/var/lib/dell-battery-balance /etc/dell-battery-balance -/var/lib/dell-battery-balance-wake -/run/dell-battery-balance-cycles",
            "PrivateNetwork=yes",
            "PrivateDevices=yes",
            "ProtectKernelModules=yes",
            "ProtectKernelLogs=yes",
            "ProtectControlGroups=yes",
            "ProtectHostname=yes",
            "ProtectProc=invisible",
            "SystemCallFilter=@system-service",
            "SystemCallFilter=~@privileged @resources",
        )
        for name in (
            "dell-battery-balance.service",
            "dell-battery-balance-check.service",
        ):
            with self.subTest(unit=name):
                dirs = _unit_directives(SYSTEMD / name)
                self.assertNotIn(
                    "ConditionPathExists=/sys/class/power_supply/BAT0", dirs
                )
                self.assertNotIn("ProcSubset=pid", dirs)
                self.assertNotIn("ProtectKernelTunables=yes", dirs)
                self.assertNotIn("ProtectClock=yes", dirs)
                for directive in required:
                    self.assertIn(directive, dirs)

    def test_install_sh_hardening_and_resume_unit(self):
        text = _read_text(ROOT / "install.sh")
        self.assertIn("systemd/dell-battery-balance-resume.service", text)
        self.assertIn("systemctl enable dell-battery-balance-resume.service", text)
        self.assertIn('install -d -m755 -o root -g root "/var/lib/$SVC-wake"', text)
        self.assertIn("O_NOFOLLOW", text)
        self.assertIn("os.fchown", text)
        self.assertIn("os.fchmod", text)
        self.assertIn("0o600", text)
        self.assertIn("0o644", text)
        self.assertNotIn('find "/var/lib/$SVC" -type f -exec chmod', text)
        self.assertIn('install -Dm644 -o root -g root "$tmp_modload" "$MODLOAD"', text)
        self.assertIn('sudo -u "$SUDO_USER" -- kpackagetool6', text)
        self.assertIn("modprobe acpi_call failed", text)
        self.assertIn("failed to install acpi-call-dkms", text)

    def test_install_sh_fd_tightening_enforces_modes_and_refuses_symlinks(self):
        text = _read_text(ROOT / "install.sh")
        marker = '/usr/bin/python3 -I - "$SVC" "/var/lib/$SVC" "/etc/$SVC" "$src/config/config.toml.default" <<\'PY\'\n'
        self.assertIn(marker, text)
        py_src = text.split(marker, 1)[1].split("\nPY\n", 1)[0]

        _, _, user_name, _ = _unpriv_identity()
        default_cfg = ROOT / "config" / "config.toml.default"

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            state_dir = d / "state"
            etc_dir = d / "etc"
            state_dir.mkdir()
            etc_dir.mkdir()
            lock = state_dir / "state.lock"
            lock.write_text("", encoding="utf-8")
            lock.chmod(0o664)
            state_json = state_dir / "state.json"
            state_json.write_text("{}\n", encoding="utf-8")
            state_json.chmod(0o664)

            def run_block():
                return subprocess.run(
                    [
                        "/usr/bin/python3",
                        "-I",
                        "-c",
                        py_src,
                        user_name,
                        str(state_dir),
                        str(etc_dir),
                        str(default_cfg),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                    **_prepare_unpriv_kwargs(td),
                )

            # Fresh install creates config.toml 0644 and tightens state files.
            r = run_block()
            self.assertEqual(r.returncode, 0, r.stderr)
            cfg = etc_dir / "config.toml"
            self.assertTrue(cfg.is_file() and not cfg.is_symlink())
            self.assertEqual(stat.S_IMODE(cfg.stat().st_mode), 0o644)
            self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(state_json.stat().st_mode), 0o644)

            # Upgrade tightens existing 0664 config.toml back to 0644.
            cfg.chmod(0o664)
            r = run_block()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(stat.S_IMODE(cfg.stat().st_mode), 0o644)

            # Symlink at config.toml is refused without touching target.
            victim = d / "victim"
            victim.write_text("keep\n", encoding="utf-8")
            victim.chmod(0o600)
            cfg.unlink()
            cfg.symlink_to(victim)
            r = run_block()
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("symlink", r.stderr)
            self.assertEqual(stat.S_IMODE(victim.stat().st_mode), 0o600)

            # Symlink planted inside state_dir is also refused.
            cfg.unlink()
            (state_dir / "evil-link").symlink_to(victim)
            r = run_block()
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("symlink", r.stderr)
            self.assertEqual(stat.S_IMODE(victim.stat().st_mode), 0o600)

    def test_uninstall_sh_hardening_resume_and_user_preservation(self):
        text = _read_text(ROOT / "uninstall.sh")
        self.assertIn('systemctl disable --now "$SVC-resume.service"', text)
        self.assertIn('systemctl stop "$SVC.service" "$SVC-check.service"', text)
        self.assertIn('"/etc/systemd/system/$SVC-resume.service"', text)
        self.assertIn("${SVC:?}", text)
        self.assertIn('sudo -u "$SUDO_USER" -- kpackagetool6', text)
        self.assertIn("firmware charge thresholds", text)
        self.assertIn('if wake_mark_raw="$(timeout -k 5 5 head -c 32', text)
        self.assertIn('"$wake_live" == "$wake_mark"', text)

        purge_idx = text.index("if [[ $purge -eq 1 ]]; then")
        self.assertGreater(text.index('rm -f "/etc/${SVC:?}-admin.toml"'), purge_idx)
        self.assertGreater(text.index('userdel "$SVC"'), purge_idx)
        self.assertGreater(text.index('groupdel "$SVC"'), purge_idx)


if __name__ == "__main__":
    unittest.main()

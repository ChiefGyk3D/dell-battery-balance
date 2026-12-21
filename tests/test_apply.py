import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))


class ApplyBands(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DBB_SYSFS_ROOT"] = self.tmp.name
        for m in list(sys.modules):
            if m.startswith("dbb"):
                del sys.modules[m]
        from dbb import apply, sysfs
        from dbb import state as st
        from tests.fakesys import FakeSys

        self.apply, self.st, self.sysfs = apply, st, sysfs
        self.fs = FakeSys(self.tmp.name)
        self.fs.bat(
            "BAT0",
            charge_types="Trickle Fast Standard [Adaptive] Custom",
            start=50,
            stop=90,
        )
        self.fs.bat("BAT1")
        for slot in ("BAT0", "BAT1"):
            mode, a, b = sysfs.SYSMAN_ATTRS[slot]
            self.fs.sysman_attr(mode, "Adaptive")
            self.fs.sysman_attr(a, "50", possible=None)
            self.fs.sysman_attr(b, "90", possible=None)
        self.state = st.new_state()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DBB_SYSFS_ROOT", None)

    def test_writes_and_reads_back(self):
        r = self.apply.apply_bands({"BAT0": (50, 80), "BAT1": (50, 80)}, self.state)
        self.assertEqual(sorted(r["written"]), ["BAT0", "BAT1"])
        self.assertEqual(r["mismatch"], [])
        self.assertEqual(
            self.fs.read(
                "class/firmware-attributes/dell-wmi-sysman/attributes/SliceBattChargeCfg/current_value"
            ),
            "Custom",
        )
        self.assertEqual(
            self.fs.read(
                "class/firmware-attributes/dell-wmi-sysman/attributes/SliceBattCustomChargeStop/current_value"
            ),
            "80",
        )
        self.assertEqual(self.state["firmware"]["BAT1"]["observed"], [50, 80])

    def test_skips_when_already_observed(self):
        self.apply.apply_bands({"BAT0": (50, 80)}, self.state)
        r = self.apply.apply_bands({"BAT0": (50, 80)}, self.state)
        self.assertEqual(r["skipped"], ["BAT0"])
        self.assertEqual(r["written"], [])

    def test_mismatch_recorded(self):
        # Make the stop attribute refuse the write, leaving the old value. Done by
        # wrapping the write rather than chmod, because root ignores file modes.
        real = self.sysfs.write_sysman

        def refuse_stop(attr, value, password=None):
            if attr == "SliceBattCustomChargeStop":
                return f"{attr}: [Errno 13] Permission denied"
            return real(attr, value, password)

        with mock.patch.object(self.sysfs, "write_sysman", side_effect=refuse_stop):
            r = self.apply.apply_bands({"BAT1": (50, 70)}, self.state)
        self.assertIn("BAT1", r["errors"])
        self.assertEqual(self.state["firmware"]["BAT1"]["requested"], [50, 70])
        self.assertNotEqual(self.state["firmware"]["BAT1"]["observed"], [50, 70])
        self.assertIn("BAT1", r["mismatch"])
        self.assertEqual(self.state["events"][-1]["kind"], "firmware")

    def test_read_applied_band_requires_custom_mode(self):
        # Default FakeSys sets mode="Adaptive" with start=50, stop=90.
        self.assertIsNone(self.sysfs.read_applied_band("BAT0"))
        self.fs.sysman_attr("PrimaryBattChargeCfg", "Custom")
        self.assertEqual(self.sysfs.read_applied_band("BAT0"), (50, 90))
        # Power-supply fallback when sysman mode is absent.
        (
            self.fs.root
            / "class/firmware-attributes/dell-wmi-sysman/attributes/PrimaryBattChargeCfg/current_value"
        ).unlink()
        self.assertIsNone(self.sysfs.read_applied_band("BAT0"))
        self.fs._w("class/power_supply/BAT0/charge_types", "Standard Adaptive [Custom]")
        self.assertEqual(self.sysfs.read_applied_band("BAT0"), (50, 90))

    def test_apply_bands_checks_live_firmware_boot_id_and_force(self):
        self.apply.apply_bands({"BAT0": (50, 80)}, self.state, current_boot_id="boot-1")
        # Live firmware drifted back to Adaptive: must rewrite instead of skipping.
        self.fs.sysman_attr("PrimaryBattChargeCfg", "Adaptive")
        r = self.apply.apply_bands(
            {"BAT0": (50, 80)}, self.state, current_boot_id="boot-1"
        )
        self.assertEqual(r["written"], ["BAT0"])
        self.assertEqual(r["skipped"], [])
        # New boot_id: must rewrite even when live firmware matches.
        r2 = self.apply.apply_bands(
            {"BAT0": (50, 80)}, self.state, current_boot_id="boot-2"
        )
        self.assertEqual(r2["written"], ["BAT0"])
        # Explicit force=True (balance --apply): always writes.
        r3 = self.apply.apply_bands(
            {"BAT0": (50, 80)}, self.state, force=True, current_boot_id="boot-2"
        )
        self.assertEqual(r3["written"], ["BAT0"])

    def test_apply_band_orders_writes_safely_when_raising_and_lowering(self):
        # Simulate strict firmware on BAT1 that rejects start >= stop on every write.
        self.fs.sysman_attr("SliceBattChargeCfg", "Custom")
        self.fs.sysman_attr("SliceBattCustomChargeStart", "50", possible=None)
        self.fs.sysman_attr("SliceBattCustomChargeStop", "60", possible=None)
        real = self.sysfs.write_sysman
        order_seen = []

        def strict_write(attr, value, password=None):
            order_seen.append((attr, value))
            if attr == "SliceBattCustomChargeStart":
                cur_stop = int(
                    self.fs.read(
                        "class/firmware-attributes/dell-wmi-sysman/attributes/SliceBattCustomChargeStop/current_value"
                    )
                )
                if int(value) >= cur_stop:
                    return f"{attr}: [Errno 22] Invalid argument"
            elif attr == "SliceBattCustomChargeStop":
                cur_start = int(
                    self.fs.read(
                        "class/firmware-attributes/dell-wmi-sysman/attributes/SliceBattCustomChargeStart/current_value"
                    )
                )
                if cur_start >= int(value):
                    return f"{attr}: [Errno 22] Invalid argument"
            return real(attr, value, password)

        with mock.patch.object(self.sysfs, "write_sysman", side_effect=strict_write):
            _msg, err = self.sysfs.apply_band("BAT1", 80, 90, dry_run=False)
            self.assertIsNone(err)
            self.assertEqual(
                order_seen[1:],
                [("SliceBattCustomChargeStop", 90), ("SliceBattCustomChargeStart", 80)],
            )
            order_seen.clear()
            _msg, err = self.sysfs.apply_band("BAT1", 50, 60, dry_run=False)
            self.assertIsNone(err)
            self.assertEqual(
                order_seen[1:],
                [("SliceBattCustomChargeStart", 50), ("SliceBattCustomChargeStop", 60)],
            )

    def test_write_sysman_clears_admin_password_on_success_and_error(self):
        pw_file = (
            self.fs.root
            / "class/firmware-attributes/dell-wmi-sysman/authentication/Admin/current_password"
        )
        err = self.sysfs.write_sysman(
            "PrimaryBattChargeCfg", "Custom", password="secret"
        )
        self.assertIsNone(err)
        self.assertEqual(pw_file.read_text(), "")
        # Also cleared when the target write itself fails.
        attr_path = (
            self.fs.root
            / "class/firmware-attributes/dell-wmi-sysman/attributes/PrimaryBattChargeCfg/current_value"
        )
        with mock.patch.object(
            type(attr_path), "write_text", side_effect=[None, OSError("fail"), None]
        ) as m:
            err = self.sysfs.write_sysman(
                "PrimaryBattChargeCfg", "Custom", password="secret"
            )
        self.assertIsNotNone(err)
        self.assertEqual(m.call_args_list[-1].args, ("",))

    def test_write_sysman_surfaces_admin_password_clear_failure(self):
        attr_path = (
            self.fs.root
            / "class/firmware-attributes/dell-wmi-sysman/attributes/PrimaryBattChargeCfg/current_value"
        )
        # Main write succeeds, clearing Admin/current_password fails -> must report error.
        with mock.patch.object(
            type(attr_path),
            "write_text",
            side_effect=[None, None, OSError("clear denied")],
        ):
            err = self.sysfs.write_sysman(
                "PrimaryBattChargeCfg", "Custom", password="secret"
            )
        self.assertIsNotNone(err)
        self.assertIn("failed to clear admin password", err)
        # Main write fails AND clearing fails -> both errors surfaced.
        with mock.patch.object(
            type(attr_path),
            "write_text",
            side_effect=[None, OSError("write denied"), OSError("clear denied")],
        ):
            err2 = self.sysfs.write_sysman(
                "PrimaryBattChargeCfg", "Custom", password="secret"
            )
        self.assertIn("write denied", err2)
        self.assertIn("failed to clear admin password", err2)

    def test_write_sysman_clears_password_even_when_password_write_fails(self):
        attr_path = (
            self.fs.root
            / "class/firmware-attributes/dell-wmi-sysman/attributes/PrimaryBattChargeCfg/current_value"
        )
        with mock.patch.object(
            type(attr_path),
            "write_text",
            side_effect=[OSError("pw rejected"), None],
        ) as m:
            err = self.sysfs.write_sysman(
                "PrimaryBattChargeCfg", "Custom", password="secret"
            )
        self.assertIn("admin password rejected", err)
        self.assertEqual(m.call_args_list[-1].args, ("",))
        # Also surface clear error if clearing fails after password-write error.
        with mock.patch.object(
            type(attr_path),
            "write_text",
            side_effect=[OSError("pw rejected"), OSError("clear failed")],
        ):
            err2 = self.sysfs.write_sysman(
                "PrimaryBattChargeCfg", "Custom", password="secret"
            )
        self.assertIn("admin password rejected", err2)
        self.assertIn("failed to clear admin password", err2)

    def test_apply_band_bat0_preserves_password_clear_error_on_fallback_success(self):
        # Even when BAT0 power_supply fallback succeeds, a failed Admin/current_password
        # clear from write_sysman must never be silently discarded.
        with mock.patch.object(
            self.sysfs,
            "write_sysman",
            return_value="failed to clear admin password: [Errno 13] Permission denied",
        ):
            _msg, err = self.sysfs.apply_band(
                "BAT0", 50, 80, password="secret", dry_run=False
            )
        self.assertIsNotNone(err)
        self.assertIn("failed to clear admin password", err)

    def test_read_password_enforces_mode_and_regular_file(self):
        from pathlib import Path

        from dbb import config

        cfg = config.default_config()
        pw = Path(self.tmp.name) / "bios.pw"
        pw.write_text("topsecret\n")
        cfg["general"]["bios_password_file"] = str(pw)
        os.chmod(pw, 0o644)
        self.assertIsNone(self.apply.read_password(cfg))
        os.chmod(pw, 0o640)
        self.assertIsNone(self.apply.read_password(cfg))
        os.chmod(pw, 0o600)
        self.assertEqual(self.apply.read_password(cfg), "topsecret")
        link = Path(self.tmp.name) / "bios.link"
        link.symlink_to(pw)
        cfg["general"]["bios_password_file"] = str(link)
        self.assertIsNone(self.apply.read_password(cfg))

    def test_ac_discovery_uses_mains_type_with_ac_fallback(self):
        # Remove default AC dir and create ADP1 with type=Mains.
        ac_dir = self.fs.root / "class/power_supply/AC"
        (ac_dir / "online").unlink()
        ac_dir.rmdir()
        self.fs._w("class/power_supply/ADP1/type", "Mains")
        self.fs._w("class/power_supply/ADP1/online", 0)
        self.fs._w("class/power_supply/USB0/type", "USB")
        self.fs._w("class/power_supply/USB0/online", 1)
        self.assertEqual(self.sysfs.sample_all()["ac_online"], 0)
        self.fs._w("class/power_supply/ucsi-psy-0/type", "Mains")
        self.fs._w("class/power_supply/ucsi-psy-0/online", 1)
        self.assertEqual(self.sysfs.sample_all()["ac_online"], 1)

    def test_ac_discovery_returns_none_when_mains_present_but_unreadable(self):
        # Legacy AC/online is 1, but a Mains adapter exists with no readable online file:
        # must return None (unknown) rather than falling back to legacy AC/online.
        self.fs.ac(1)
        self.fs._w("class/power_supply/ADP1/type", "Mains")
        self.assertIsNone(self.sysfs.read_ac_online())

    def test_ac_discovery_partial_unreadable_mains_reports_unknown_unless_online(self):
        # Two Mains adapters: AC0 offline (0) and AC1 unreadable -> None (unknown),
        # never a false "on battery" (0) reading.
        ac_dir = self.fs.root / "class/power_supply/AC"
        (ac_dir / "online").unlink()
        ac_dir.rmdir()
        self.fs._w("class/power_supply/AC0/type", "Mains")
        self.fs._w("class/power_supply/AC0/online", 0)
        self.fs._w("class/power_supply/AC1/type", "Mains")
        self.assertIsNone(self.sysfs.read_ac_online())

        # If one Mains adapter is definitively online (1), return 1 even when
        # another Mains adapter is unreadable.
        self.fs._w("class/power_supply/AC0/online", 1)
        self.assertEqual(self.sysfs.read_ac_online(), 1)


if __name__ == "__main__":
    unittest.main()

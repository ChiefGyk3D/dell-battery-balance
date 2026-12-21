"""dbb.state unit tests that don't need the full CLI harness."""

import datetime
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))


class SampleLogPath(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DBB_STATE_DIR"] = self.tmp.name
        for m in list(sys.modules):
            if m.startswith("dbb"):
                del sys.modules[m]

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DBB_STATE_DIR", None)
        for m in list(sys.modules):
            if m.startswith("dbb"):
                del sys.modules[m]

    def test_sample_log_path_for_a_2027_timestamp(self):
        from dbb import state as st

        ts = datetime.datetime(2027, 6, 1, tzinfo=datetime.timezone.utc).timestamp()
        self.assertEqual(st.sample_log_path(ts).name, "samples-2027.csv")

    def _touch(self, *names):
        for n in names:
            with open(os.path.join(self.tmp.name, n), "w") as fh:
                fh.write("x\n")

    def test_prune_keeps_the_newest_n_years_and_nothing_else_is_touched(self):
        from dbb import state as st

        self._touch(
            "samples-2022.csv",
            "samples-2023.csv",
            "samples-2024.csv",
            "samples-2025.csv",
            "samples-2026.csv",
            "samples.csv",
            "samples-2019.csv.bak",
            "state.json",
            "metrics.prom",
        )
        now = datetime.datetime(2026, 9, 13, tzinfo=datetime.timezone.utc).timestamp()
        removed = st.prune_sample_logs(now, keep_years=3)
        self.assertEqual(removed, ["samples-2022.csv", "samples-2023.csv"])
        left = sorted(os.listdir(self.tmp.name))
        self.assertEqual(
            left,
            [
                "metrics.prom",
                "samples-2019.csv.bak",
                "samples-2024.csv",
                "samples-2025.csv",
                "samples-2026.csv",
                "samples.csv",
                "state.json",
            ],
        )

    def test_prune_with_nothing_old_removes_nothing(self):
        from dbb import state as st

        self._touch("samples-2026.csv")
        now = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc).timestamp()
        self.assertEqual(st.prune_sample_logs(now, keep_years=1), [])
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "samples-2026.csv")))

    def test_prune_of_a_missing_state_dir_is_a_no_op(self):
        os.environ["DBB_STATE_DIR"] = os.path.join(self.tmp.name, "nope")
        for m in list(sys.modules):
            if m.startswith("dbb"):
                del sys.modules[m]
        from dbb import state as st2

        self.assertEqual(st2.prune_sample_logs(0.0, keep_years=3), [])


class EventIds(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["DBB_STATE_DIR"] = self.tmp.name
        for m in list(sys.modules):
            if m.startswith("dbb"):
                del sys.modules[m]

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("DBB_STATE_DIR", None)
        for m in list(sys.modules):
            if m.startswith("dbb"):
                del sys.modules[m]

    def test_ids_increase_and_survive_the_trim(self):
        from dbb import state as st

        s = st.new_state()
        for i in range(503):
            st.add_event(s, "test", str(i))
        ids = [e["id"] for e in s["events"]]
        self.assertEqual(len(ids), 500)
        self.assertEqual(ids[0], 4)  # the first three were trimmed
        self.assertEqual(ids[-1], 503)
        self.assertEqual(s["next_event_id"], 504)

    def test_old_events_are_numbered_once_on_load(self):
        from dbb import state as st

        s = st.new_state()
        s["events"] = [
            {"ts": "t1", "kind": "pack", "detail": "a"},
            {"ts": "t2", "kind": "profile", "detail": "b"},
        ]
        s.pop("next_event_id")
        st.save_state(s)
        loaded = st.load_state()
        self.assertEqual([e["id"] for e in loaded["events"]], [1, 2])
        self.assertEqual(loaded["next_event_id"], 3)
        st.add_event(loaded, "x", "c")
        self.assertEqual(loaded["events"][-1]["id"], 3)

    def test_event_details_strip_control_chars(self):
        from dbb import state as st

        s = st.new_state()
        st.add_event(s, "test\x1b", "line1\r\nline2\x00\x1b[31m")
        self.assertEqual(s["events"][-1]["kind"], "test")
        self.assertEqual(s["events"][-1]["detail"], "line1  line2[31m")

    def test_save_creates_bak_and_load_recovers_from_corrupt_state(self):
        import io
        from contextlib import redirect_stderr

        from dbb import state as st

        s = st.new_state()
        s["sessions"] = 7
        st.save_state(s)
        s["sessions"] = 8
        st.save_state(s)
        bak = st.STATE_FILE.with_name(st.STATE_FILE.name + ".bak")
        self.assertTrue(bak.exists())
        st.STATE_FILE.write_text("{truncated")
        err = io.StringIO()
        with redirect_stderr(err):
            recovered = st.load_state()
        self.assertEqual(recovered["sessions"], 7)
        self.assertIn("recovered from", err.getvalue())

    def test_state_lock_times_out_when_contended(self):
        import fcntl

        from dbb import state as st

        lock_path = st.STATE_DIR / "state.lock"
        fd = os.open(lock_path, os.O_RDONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaises(TimeoutError), st.state_lock(timeout=0.1):
                pass
        finally:
            os.close(fd)
        self.assertEqual(os.stat(lock_path).st_mode & 0o777, 0o600)

    def test_state_lock_rejects_fifo_without_blocking(self):
        from dbb import io as dbb_io
        from dbb import state as st

        lock_path = st.STATE_DIR / "state.lock"
        os.mkfifo(lock_path)
        with self.assertRaises(dbb_io.UnsafeFileError), st.state_lock(timeout=0.1):
            pass

    def test_append_log_rejects_symlink_and_fifo_without_touching_target(self):
        from pathlib import Path

        from dbb import state as st

        ts = datetime.datetime(2026, 9, 13, tzinfo=datetime.timezone.utc).timestamp()
        sample = {
            "ts": ts,
            "boot_id": "b",
            "ac_online": 1,
            "bats": {
                "BAT0": {
                    "status": "Full",
                    "capacity": 100,
                    "charge_now_uah": 4600000,
                    "charge_full_uah": 4600000,
                    "voltage_now_uv": 11400000,
                    "current_now_ua": 0,
                    "temp_dc": 300,
                }
            },
        }
        log_path = st.sample_log_path(ts)
        victim = Path(self.tmp.name) / "victim.txt"
        victim.write_text("untouched\n")
        os.chmod(victim, 0o600)
        os.symlink(victim, log_path)
        with self.assertRaises(OSError):
            st.append_log(sample)
        self.assertEqual(victim.read_text(), "untouched\n")
        self.assertEqual(os.stat(victim).st_mode & 0o777, 0o600)

        log_path.unlink()
        os.mkfifo(log_path)
        with self.assertRaises(OSError):
            st.append_log(sample)

    def test_save_state_does_not_overwrite_valid_bak_with_corrupt_primary(self):
        from dbb import state as st

        s = st.new_state()
        s["sessions"] = 42
        st.save_state(s)
        s["sessions"] = 43
        st.save_state(s)
        bak = st.STATE_FILE.with_name(st.STATE_FILE.name + ".bak")
        self.assertIn('"sessions": 42', bak.read_text())

        # Corrupt primary state.json; saving a new state must keep bak intact.
        st.STATE_FILE.write_text("{corrupt")
        s["sessions"] = 44
        st.save_state(s)
        self.assertIn('"sessions": 42', bak.read_text())
        self.assertIn('"sessions": 44', st.STATE_FILE.read_text())

    def test_load_state_recovers_from_bak_on_malformed_structure_dups_and_nan(self):
        import io
        import json
        from contextlib import redirect_stderr

        from dbb import state as st

        s = st.new_state()
        s["sessions"] = 11
        st.save_state(s)
        s["sessions"] = 12
        st.save_state(s)

        valid_tenure = {
            "id": 1,
            "slot": "BAT0",
            "pack": None,
            "start_ts": 100.0,
            "end_ts": None,
            "design_uah": 4600000,
            "discharge_uah": 0.0,
            "charge_uah": 0.0,
            "calendar_score": 0.0,
            "soc_hours": 0.0,
            "soc_hours_sum": 0.0,
            "seconds_ge_90": 0.0,
            "seconds_observed": 0.0,
            "samples": 0,
        }
        tenure_missing_pack = {k: v for k, v in valid_tenure.items() if k != "pack"}
        tenure_missing_end_ts = {k: v for k, v in valid_tenure.items() if k != "end_ts"}
        tenure_missing_samples = {
            k: v for k, v in valid_tenure.items() if k != "samples"
        }
        tenure_unknown_pack = {**valid_tenure, "pack": "GHOST"}

        for label, bad_json in (
            ("null event entry", '{"version": 2, "events": [null]}'),
            ("empty event dict", '{"version": 2, "events": [{}]}'),
            ("malformed tenure", '{"version": 2, "tenures": [{"id": 1}]}'),
            (
                "tenure missing pack",
                json.dumps({"version": 2, "tenures": [tenure_missing_pack]}),
            ),
            (
                "tenure missing end_ts",
                json.dumps({"version": 2, "tenures": [tenure_missing_end_ts]}),
            ),
            (
                "tenure missing samples",
                json.dumps({"version": 2, "tenures": [tenure_missing_samples]}),
            ),
            (
                "tenure unknown pack",
                json.dumps(
                    {"version": 2, "packs": {}, "tenures": [tenure_unknown_pack]}
                ),
            ),
            (
                "tenure named pack when packs omitted",
                json.dumps({"version": 2, "tenures": [tenure_unknown_pack]}),
            ),
            (
                "slots references unknown tenure",
                json.dumps({"version": 2, "tenures": [], "slots": {"BAT0": 99}}),
            ),
            (
                "slots.BAT0 references BAT1 tenure",
                json.dumps(
                    {
                        "version": 2,
                        "tenures": [{**valid_tenure, "slot": "BAT1"}],
                        "slots": {"BAT0": 1},
                    }
                ),
            ),
            (
                "slots.BAT0 references closed tenure",
                json.dumps(
                    {
                        "version": 2,
                        "tenures": [{**valid_tenure, "end_ts": 200.0}],
                        "slots": {"BAT0": 1},
                    }
                ),
            ),
            (
                "pending.BAT0 references BAT1 tenure",
                json.dumps(
                    {
                        "version": 2,
                        "tenures": [{**valid_tenure, "slot": "BAT1"}],
                        "slots": {"BAT1": 1},
                        "pending": {
                            "BAT0": {
                                "tenure_id": 1,
                                "guess": "unsure",
                                "reason": "insert",
                                "opened_ts": "2026-01-01T00:00:00+00:00",
                            }
                        },
                    }
                ),
            ),
            (
                "pending.BAT0 references closed BAT0 tenure while another occupies slots.BAT0",
                json.dumps(
                    {
                        "version": 2,
                        "tenures": [
                            {**valid_tenure, "id": 1, "end_ts": 200.0},
                            {**valid_tenure, "id": 2, "end_ts": None},
                        ],
                        "slots": {"BAT0": 2},
                        "pending": {
                            "BAT0": {
                                "tenure_id": 1,
                                "guess": "unsure",
                                "reason": "insert",
                                "opened_ts": "2026-01-01T00:00:00+00:00",
                            }
                        },
                    }
                ),
            ),
            (
                "pending.BAT0 open tenure does not match slots.BAT0",
                json.dumps(
                    {
                        "version": 2,
                        "tenures": [
                            {**valid_tenure, "id": 1, "end_ts": None},
                            {**valid_tenure, "id": 2, "end_ts": None},
                        ],
                        "slots": {"BAT0": 2},
                        "pending": {
                            "BAT0": {
                                "tenure_id": 1,
                                "guess": "unsure",
                                "reason": "insert",
                                "opened_ts": "2026-01-01T00:00:00+00:00",
                            }
                        },
                    }
                ),
            ),
            (
                "closed tenure carries non-dict deferred_question",
                json.dumps(
                    {
                        "version": 2,
                        "tenures": [
                            {
                                **valid_tenure,
                                "id": 1,
                                "end_ts": 200.0,
                                "deferred_question": "corrupt",
                            }
                        ],
                        "slots": {"BAT0": None},
                    }
                ),
            ),
            (
                "deferred_question tenure_id mismatch",
                json.dumps(
                    {
                        "version": 2,
                        "tenures": [
                            valid_tenure,
                            {
                                **valid_tenure,
                                "id": 2,
                                "deferred_question": {
                                    "tenure_id": 1,
                                    "guess": "unsure",
                                    "reason": "insert",
                                    "opened_ts": "2026-01-01T00:00:00+00:00",
                                },
                            },
                        ],
                    }
                ),
            ),
            (
                "pending references unknown tenure",
                json.dumps(
                    {
                        "version": 2,
                        "tenures": [],
                        "pending": {
                            "BAT0": {
                                "tenure_id": 99,
                                "guess": "unsure",
                                "reason": "insert",
                                "opened_ts": "2026-01-01T00:00:00+00:00",
                            }
                        },
                    }
                ),
            ),
            (
                "last.bats non-numeric charge_now_uah",
                json.dumps(
                    {
                        "version": 2,
                        "last": {
                            "ts": 100.0,
                            "ac_online": 1,
                            "bats": {"BAT0": {"charge_now_uah": "bad", "capacity": 50}},
                        },
                    }
                ),
            ),
            (
                "last.bats non-numeric capacity",
                json.dumps(
                    {
                        "version": 2,
                        "last": {
                            "ts": 100.0,
                            "ac_online": 1,
                            "bats": {
                                "BAT0": {"charge_now_uah": 1000, "capacity": "bad"}
                            },
                        },
                    }
                ),
            ),
            (
                "last.bats bool capacity",
                json.dumps(
                    {
                        "version": 2,
                        "last": {
                            "ts": 100.0,
                            "ac_online": 1,
                            "bats": {
                                "BAT0": {"charge_now_uah": 1000, "capacity": True}
                            },
                        },
                    }
                ),
            ),
            (
                "firmware invalid observed band",
                json.dumps(
                    {
                        "version": 2,
                        "firmware": {
                            "BAT0": {
                                "ts": "2026-01-01T00:00:00+00:00",
                                "requested": [50, 80],
                                "observed": [True, 80],
                            }
                        },
                    }
                ),
            ),
            (
                "policy invalid roles",
                json.dumps(
                    {
                        "version": 2,
                        "policy": {
                            "ts": "2026-01-01T00:00:00+00:00",
                            "roles": {"BAT0": 123},
                        },
                    }
                ),
            ),
            (
                "non-dict config_snapshot",
                json.dumps({"version": 2, "config_snapshot": "oops"}),
            ),
            ("pack missing retired", '{"version": 2, "packs": {"A": {"label": "A"}}}'),
            (
                "pack missing label",
                '{"version": 2, "packs": {"A": {"retired": false}}}',
            ),
            ("firmware missing ts", '{"version": 2, "firmware": {"BAT0": {}}}'),
            ("malformed pending", '{"version": 2, "pending": {"BAT0": {}}}'),
            ("duplicate keys", '{"version": 2, "sessions": 1, "sessions": 2}'),
            ("NaN constant", '{"version": 2, "ac_run_start_ts": NaN}'),
            ("overflowing float 1e999", '{"version": 2, "ac_run_start_ts": 1e999}'),
            (
                "nested overflowing float 1e999",
                '{"version": 2, "packs": {"A": {"label": "A", "retired": false, "removed_ts": 1e999}}}',
            ),
            ("non-list events", '{"version": 2, "events": "oops"}'),
            ("non-dict packs", '{"version": 2, "packs": "oops"}'),
        ):
            with self.subTest(label=label):
                st.STATE_FILE.write_text(bad_json)
                err = io.StringIO()
                with redirect_stderr(err):
                    recovered = st.load_state()
                self.assertEqual(recovered["sessions"], 11)
                self.assertIn("recovered from", err.getvalue())
                # Saving after recovery must NOT copy bad_json over state.json.bak.
                bak = st.STATE_FILE.with_name(st.STATE_FILE.name + ".bak")
                st.save_state(recovered)
                self.assertIn('"sessions": 11', bak.read_text())
                # Re-seed state.json with sessions=12 so bak remains sessions=11 for next subtest.
                s["sessions"] = 12
                st.save_state(s)

    def test_legacy_invalid_dict_config_snapshot_is_cleared_not_bricked(self):
        import io
        from contextlib import redirect_stderr

        from dbb import state as st

        s = st.new_state()
        s["sessions"] = 21
        s["config_snapshot"] = {"general": {"sample_interval_s": 5}, "profiles": {}}
        st.save_state(s)
        err = io.StringIO()
        with redirect_stderr(err):
            loaded = st.load_state()
        self.assertEqual(loaded["sessions"], 21)
        self.assertIsNone(loaded["config_snapshot"])
        self.assertEqual(err.getvalue(), "")

    def test_legacy_closed_tenure_deferred_question_is_stripped_not_bricked(self):
        import io
        import json
        from contextlib import redirect_stderr

        from dbb import state as st

        # Simulate a v0.5-v0.7 state.json where close_tenure() left a legacy
        # deferred_question (even with a deleted previous_pack) on a closed tenure.
        s = st.new_state()
        s["sessions"] = 33
        s["tenures"] = [
            {
                "id": 1,
                "slot": "BAT0",
                "pack": None,
                "start_ts": 100.0,
                "end_ts": 200.0,
                "design_uah": 4600000,
                "discharge_uah": 0.0,
                "charge_uah": 0.0,
                "calendar_score": 0.0,
                "soc_hours": 0.0,
                "soc_hours_sum": 0.0,
                "seconds_ge_90": 0.0,
                "seconds_observed": 0.0,
                "samples": 0,
                "deferred_question": {
                    "tenure_id": 1,
                    "guess": "same",
                    "reason": "insert",
                    "previous_pack": "DeletedPack",
                    "delta_pct": 0.0,
                    "opened_ts": "2026-01-01T00:00:00+00:00",
                },
            }
        ]
        st.STATE_FILE.write_text(json.dumps(s))
        err = io.StringIO()
        with redirect_stderr(err):
            loaded = st.load_state()
        self.assertEqual(loaded["sessions"], 33)
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("deferred_question", loaded["tenures"][0])

    def test_load_state_recovers_from_bak_when_primary_is_missing(self):
        import io
        from contextlib import redirect_stderr

        from dbb import state as st

        s = st.new_state()
        s["sessions"] = 51
        st.save_state(s)
        s["sessions"] = 52
        st.save_state(s)
        bak = st.STATE_FILE.with_name(st.STATE_FILE.name + ".bak")
        self.assertTrue(bak.exists())
        st.STATE_FILE.unlink()
        err = io.StringIO()
        with redirect_stderr(err):
            recovered = st.load_state()
        self.assertEqual(recovered["sessions"], 51)
        self.assertIn("missing; recovered from", err.getvalue())

        # Missing primary with corrupt backup must fail closed rather than resetting to new_state().
        bak.write_text("{corrupt")
        with self.assertRaises(SystemExit):
            st.load_state()

    def test_save_state_propagates_permission_error_on_existing_primary(self):
        from unittest import mock

        from dbb import state as st

        s = st.new_state()
        s["sessions"] = 1
        st.save_state(s)
        s["sessions"] = 2
        with (
            mock.patch.object(
                st, "read_regular_file", side_effect=PermissionError("denied")
            ),
            self.assertRaises(PermissionError),
        ):
            st.save_state(s)
        # Original state.json was not overwritten.
        self.assertIn('"sessions": 1', st.STATE_FILE.read_text())

    def test_rename_and_reset_pack_keep_deferred_question_save_reload_valid(self):
        import io
        from contextlib import redirect_stderr
        from types import SimpleNamespace

        from dbb import cli, registry, wear
        from dbb import state as st

        def bat(eppid="CN0XXXXXSLW0000E00AAA01"):
            return {
                "status": "Discharging",
                "capacity": 50,
                "charge_now_uah": 2300000,
                "charge_full_uah": 4600000,
                "charge_full_design_uah": 4600000,
                "voltage_now_uv": 11400000,
                "voltage_min_design_uv": 11400000,
                "current_now_ua": 0,
                "temp_dc": 313,
                "present": 1,
                "eppid": eppid,
                "serial": "101",
                "model": None,
            }

        s = st.new_state()
        wear.integrate(
            s, {"ts": 100.0, "boot_id": "b", "ac_online": 1, "bats": {"BAT0": bat()}}
        )
        registry.assign(s, "BAT0", "Alpha", new=True)
        registry.note_absent(s, "BAT0", 200.0)
        # Reinsert with an ePPID so observe() creates a deferred_question pointing to previous_pack="Alpha".
        wear.integrate(
            s,
            {
                "ts": 300.0,
                "boot_id": "b",
                "ac_online": 1,
                "bats": {"BAT0": bat(eppid="CN0XXXXXSLW0000E00ABA01")},
            },
        )
        t = registry.open_tenure(s, "BAT0")
        self.assertEqual(t["deferred_question"]["previous_pack"], "Alpha")
        st.save_state(s)

        # Rename Alpha -> Beta: deferred_question must update and reload cleanly without fallback.
        registry.rename_pack(s, "Alpha", "Beta")
        self.assertEqual(t["deferred_question"]["previous_pack"], "Beta")
        st.save_state(s)
        err = io.StringIO()
        with redirect_stderr(err):
            reloaded = st.load_state()
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(
            registry.open_tenure(reloaded, "BAT0")["deferred_question"][
                "previous_pack"
            ],
            "Beta",
        )

        # Reset --pack Beta: deferred_question must clear previous_pack and reload cleanly.
        cli.cmd_reset(SimpleNamespace(slot=None, pack="Beta", all=False))
        err2 = io.StringIO()
        with redirect_stderr(err2):
            reloaded2 = st.load_state()
        self.assertEqual(err2.getvalue(), "")
        dq = registry.open_tenure(reloaded2, "BAT0")["deferred_question"]
        self.assertIsNone(dq["previous_pack"])
        self.assertEqual(dq["guess"], "unsure")

        # Closing a tenure before DEFER_SAMPLES clears deferred_question and reloads cleanly.
        registry.note_absent(reloaded2, "BAT0", 400.0)
        self.assertNotIn("deferred_question", reloaded2["tenures"][-1])
        st.save_state(reloaded2)
        err3 = io.StringIO()
        with redirect_stderr(err3):
            st.load_state()
        self.assertEqual(err3.getvalue(), "")


if __name__ == "__main__":
    unittest.main()

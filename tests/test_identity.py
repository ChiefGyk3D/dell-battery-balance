"""Pack identity read from the pack itself (ePPID + serial), when it has one."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))
from dbb import registry, wear
from dbb import state as st

DESIGN = 4646000
# Placeholders shaped like a Dell ePPID; never a real pack's.
EPPID_X = "CN0XXXXXSLW0000E00AAA01"
EPPID_Y = "CN0XXXXXSLW0000E00ABA01"
EPPID_Z = "CN0XXXXXSLW0000E00ACA01"


# A model name whose part number the placeholder ePPIDs carry (CN0XXXXX...),
# as a genuine DRPTT67 pack's ePPID carries DRPTT.
MODEL = "DELL XXXXX67"
GENUINE = "CN0XXXXXSLW0000E00ADA01"
CLONE = "CCDELLPN0000XXXXXXXXX00"  # the clone pair's shape: no part number


def bat(
    charge=2300000,
    full=DESIGN,
    capacity=50,
    eppid=EPPID_X,
    serial="101",
    design=DESIGN,
    model=None,
):
    return {
        "status": "Discharging",
        "capacity": capacity,
        "charge_now_uah": charge,
        "charge_full_uah": full,
        "charge_full_design_uah": design,
        "voltage_now_uv": 11400000,
        "voltage_min_design_uv": 11400000,
        "current_now_ua": 0,
        "temp_dc": 313,
        "present": 1,
        "eppid": eppid,
        "serial": serial,
        "model": model,
    }


def sample(ts, ac=1, **bats):
    return {"ts": float(ts), "boot_id": "b", "ac_online": ac, "bats": bats}


def tick(s, ts, **bats):
    wear.integrate(s, sample(ts, **bats))


class Fingerprint(unittest.TestCase):
    def test_serial_is_not_part_of_it(self):
        # Measured 2026-09-27: BAT1's serial_number mirrored BAT0's for a
        # whole session while BAT1's eppid stayed its own.
        self.assertEqual(
            registry.fingerprint(bat(serial="999")), registry.fingerprint(bat())
        )

    def test_eppid_and_serial(self):
        self.assertEqual(registry.fingerprint(bat()), EPPID_X)

    def test_no_eppid_is_unreadable(self):
        for bad in (None, "", "   ", "0000000000000000000000", "CN0"):
            self.assertIsNone(registry.fingerprint(bat(eppid=bad)), bad)

    def test_missing_serial_still_reads_eppid(self):
        self.assertEqual(registry.fingerprint(bat(serial=None)), EPPID_X)


class Confirmation(unittest.TestCase):
    """A fingerprint counts only once two consecutive samples agree, and
    never when both slots read the same value."""

    def setUp(self):
        self.s = st.new_state()

    def test_one_sample_is_not_enough(self):
        tick(self.s, 0, BAT0=bat())
        self.assertIsNone(registry.slot_identity(self.s, "BAT0"))
        tick(self.s, 120, BAT0=bat())
        self.assertEqual(registry.slot_identity(self.s, "BAT0"), EPPID_X)

    def test_changing_reading_restarts_the_count(self):
        tick(self.s, 0, BAT0=bat())
        tick(self.s, 120, BAT0=bat(eppid=EPPID_Y))
        self.assertIsNone(registry.slot_identity(self.s, "BAT0"))

    def test_both_slots_identical_is_no_identity(self):
        tick(self.s, 0, BAT0=bat(), BAT1=bat())
        tick(self.s, 120, BAT0=bat(), BAT1=bat())
        self.assertIsNone(registry.slot_identity(self.s, "BAT0"))
        self.assertIsNone(registry.slot_identity(self.s, "BAT1"))

    def test_one_mirrored_sample_breaks_the_streak(self):
        # The measured BAT1 glitch: one sample returns BAT0's readings.
        tick(self.s, 0, BAT0=bat(), BAT1=bat(eppid=EPPID_Y))
        tick(self.s, 120, BAT0=bat(), BAT1=bat())
        self.assertIsNone(registry.slot_identity(self.s, "BAT1"))
        tick(self.s, 240, BAT0=bat(), BAT1=bat(eppid=EPPID_Y))
        self.assertIsNone(registry.slot_identity(self.s, "BAT1"))

    def test_removal_forgets_the_slot(self):
        tick(self.s, 0, BAT0=bat(), BAT1=bat(eppid=EPPID_Y))
        tick(self.s, 120, BAT0=bat(), BAT1=bat(eppid=EPPID_Y))
        tick(self.s, 240, BAT0=bat())
        self.assertIsNone(registry.slot_identity(self.s, "BAT1"))


class LearnAndIdentify(unittest.TestCase):
    def setUp(self):
        self.s = st.new_state()
        tick(self.s, 0, BAT0=bat(), BAT1=bat(eppid=EPPID_Y, serial="102"))
        registry.assign(self.s, "BAT0", "Alpha", new=True)
        registry.assign(self.s, "BAT1", "Bravo", new=True)
        tick(self.s, 120, BAT0=bat(), BAT1=bat(eppid=EPPID_Y, serial="102"))

    def fp(self, name):
        return self.s["packs"][name].get("fingerprint")

    def test_named_packs_learn_their_fingerprint(self):
        self.assertEqual(self.fp("Alpha"), EPPID_X)
        self.assertEqual(self.fp("Bravo"), EPPID_Y)
        self.assertEqual(registry.identity_state(self.s["packs"]["Alpha"]), "read")

    def test_a_swap_is_identified_without_asking(self):
        # Both out, then back in the other way round, charge unchanged: the
        # heuristic alone cannot see this.
        tick(self.s, 240)  # both out
        tick(self.s, 480, BAT0=bat(eppid=EPPID_Y, serial="102"), BAT1=bat())
        self.assertEqual(self.s["pending"], {})  # first sample: held back, not asked
        tick(self.s, 600, BAT0=bat(eppid=EPPID_Y, serial="102"), BAT1=bat())
        self.assertEqual(registry.open_tenure(self.s, "BAT0")["pack"], "Bravo")
        self.assertEqual(registry.open_tenure(self.s, "BAT1")["pack"], "Alpha")
        self.assertEqual(self.s["pending"], {})

    def test_a_swap_the_heuristic_missed_opens_a_tenure(self):
        # No removal seen, charge continuous: only the identity changed.
        tick(self.s, 240, BAT0=bat(eppid=EPPID_Y, serial="102"), BAT1=bat())
        self.assertEqual(
            registry.open_tenure(self.s, "BAT0")["pack"], "Alpha"
        )  # one sample
        tick(self.s, 360, BAT0=bat(eppid=EPPID_Y, serial="102"), BAT1=bat())
        self.assertEqual(registry.open_tenure(self.s, "BAT0")["pack"], "Bravo")
        self.assertEqual(registry.open_tenure(self.s, "BAT1")["pack"], "Alpha")
        kinds = [e["detail"] for e in self.s["events"]]
        self.assertTrue(any("occupancy change (identity)" in d for d in kinds), kinds)

    def ticks_until_asked(self, slot, ts, **bats):
        for i in range(registry.DEFER_SAMPLES + 2):
            tick(self.s, ts + 120 * i, **bats)
            if slot in self.s["pending"]:
                return i + 1
        return None

    def test_an_unknown_pack_is_asked_about(self):
        # No model name, so the ePPID cannot be checked against the pack's
        # own part number: asked, once the held-back window runs out.
        registry.note_absent(self.s, "BAT1", 240.0)
        n = self.ticks_until_asked(
            "BAT1", 360, BAT0=bat(), BAT1=bat(eppid=EPPID_Z, serial="103")
        )
        self.assertEqual(n, registry.DEFER_SAMPLES + 1)
        registry.assign(self.s, "BAT1", "Charlie", new=True)
        tick(self.s, 2000, BAT0=bat(), BAT1=bat(eppid=EPPID_Z, serial="103"))
        self.assertEqual(self.fp("Charlie"), EPPID_Z)

    def test_retired_pack_is_not_auto_identified(self):
        registry.note_absent(self.s, "BAT1", 240.0)
        registry.retire_pack(self.s, "Bravo")
        self.assertIsNotNone(
            self.ticks_until_asked(
                "BAT1",
                360,
                BAT0=bat(),
                BAT1=bat(eppid=EPPID_Y, serial="102", model=MODEL),
            )
        )
        self.assertIsNone(registry.open_tenure(self.s, "BAT1")["pack"])
        self.assertNotIn(
            "Charlie", self.s["packs"]
        )  # never re-registered under a new name

    def test_hand_label_contradicting_the_pack_forgets_the_fingerprint(self):
        registry.swap(self.s)
        self.assertIsNone(self.fp("Alpha"))
        self.assertIsNone(self.fp("Bravo"))
        self.assertTrue(any("forgotten" in e["detail"] for e in self.s["events"]))
        tick(self.s, 240, BAT0=bat(), BAT1=bat(eppid=EPPID_Y, serial="102"))
        # relearned under the hand labels, no tenure churn
        self.assertEqual(self.fp("Bravo"), EPPID_X)
        self.assertEqual(registry.open_tenure(self.s, "BAT0")["pack"], "Bravo")

    def test_hand_assign_against_the_reading_forgets_that_fingerprint(self):
        registry.note_absent(self.s, "BAT1", 240.0)
        tick(self.s, 360, BAT0=bat(), BAT1=bat(eppid=EPPID_Z, serial="103"))
        tick(self.s, 480, BAT0=bat(), BAT1=bat(eppid=EPPID_Z, serial="103"))
        registry.assign(self.s, "BAT1", "Bravo")  # the operator says so
        self.assertIsNone(self.fp("Bravo"))
        tick(self.s, 600, BAT0=bat(), BAT1=bat(eppid=EPPID_Z, serial="103"))
        self.assertEqual(self.fp("Bravo"), EPPID_Z)
        self.assertEqual(registry.open_tenure(self.s, "BAT1")["pack"], "Bravo")

    def test_identity_change_is_never_guessed_same(self):
        # Measured 2026-09-26: Charlie went in at 27% where Bravo left at 28%;
        # the charge-based guess said "same" while the fingerprint said no.
        near = {"eppid": EPPID_Z, "serial": "103", "charge": 2250000, "capacity": 48}
        self.assertIsNotNone(
            self.ticks_until_asked("BAT1", 240, BAT0=bat(), BAT1=bat(**near))
        )
        self.assertEqual(self.s["pending"]["BAT1"]["reason"], "identity")
        self.assertEqual(self.s["pending"]["BAT1"]["guess"], "different")

    def test_unconfirmed_contradicting_reading_is_not_credited_to_the_old_pack(self):
        # The tick that first sees a different pack must neither accrue wear
        # into the labelled pack's tenure nor overwrite where it left off.
        before = registry.open_tenure(self.s, "BAT1")
        discharged = before["discharge_uah"]
        near = {"eppid": EPPID_Z, "serial": "103", "charge": 2250000, "capacity": 48}
        tick(self.s, 240, BAT0=bat(), BAT1=bat(**near))
        tick(self.s, 360, BAT0=bat(), BAT1=bat(**near))
        self.assertEqual(before["discharge_uah"], discharged)
        self.assertEqual(before["last_capacity"], 50)
        self.assertEqual(self.s["packs"]["Bravo"]["removed_at_soc"], 50)

    def test_a_one_sample_foreign_reading_costs_nothing(self):
        # A single odd reading that goes away again: no tenure, no wear lost
        # beyond the skipped interval, and the pack keeps its label.
        tick(self.s, 240, BAT0=bat(), BAT1=bat(eppid=EPPID_Z, serial="103"))
        tick(
            self.s,
            360,
            BAT0=bat(),
            BAT1=bat(eppid=EPPID_Y, serial="102", charge=2200000),
        )
        t = registry.open_tenure(self.s, "BAT1")
        self.assertEqual(t["pack"], "Bravo")
        self.assertEqual(self.s["pending"], {})
        self.assertEqual(t["last_charge_uah"], 2200000)

    def test_mirrored_serial_does_not_hide_the_pack(self):
        # BAT1 = Bravo reporting Alpha's serial: still Bravo, no question.
        for ts in (240, 360):
            tick(self.s, ts, BAT0=bat(), BAT1=bat(eppid=EPPID_Y, serial="101"))
        self.assertEqual(registry.open_tenure(self.s, "BAT1")["pack"], "Bravo")
        self.assertEqual(self.s["pending"], {})
        self.assertEqual(self.fp("Bravo"), EPPID_Y)

    def test_swap_during_suspend_with_mirrored_serial_is_recognised(self):
        # The 2026-09-27 case: Charlie labelled in BAT1 at 80%, laptop asleep,
        # Bravo swapped in at 80% with BAT0's serial showing.
        registry.note_absent(self.s, "BAT1", 240.0)
        for ts in (360, 480):
            tick(
                self.s,
                ts,
                BAT0=bat(),
                BAT1=bat(eppid=EPPID_Z, serial="103", capacity=80, charge=3700000),
            )
        registry.assign(self.s, "BAT1", "Charlie", new=True)
        tick(
            self.s,
            600,
            BAT0=bat(),
            BAT1=bat(eppid=EPPID_Z, serial="103", capacity=80, charge=3700000),
        )
        for ts in (57000, 57120):
            tick(
                self.s,
                ts,
                BAT0=bat(),
                BAT1=bat(eppid=EPPID_Y, serial="101", capacity=79, charge=3660000),
            )
        self.assertEqual(registry.open_tenure(self.s, "BAT1")["pack"], "Bravo")
        self.assertEqual(self.s["pending"], {})
        self.assertEqual(self.s["packs"]["Charlie"]["removed_at_soc"], 80)

    def test_old_eppid_serial_fingerprints_are_migrated(self):
        self.s["packs"]["Alpha"]["fingerprint"] = f"{EPPID_X}/101"
        self.s["identity"]["slots"]["BAT0"] = {"fp": f"{EPPID_X}/101", "n": 9}
        del self.s["identity"]["eppid_only"]  # as a 0.6.0 state file has it
        tick(self.s, 240, BAT0=bat(), BAT1=bat(eppid=EPPID_Y, serial="102"))
        self.assertEqual(self.fp("Alpha"), EPPID_X)
        self.assertEqual(registry.open_tenure(self.s, "BAT0")["pack"], "Alpha")
        self.assertEqual(self.s["pending"], {})


class AutoRegister(unittest.TestCase):
    """A genuine pack never seen before is named and registered from its own
    ePPID, without asking; anything the tool cannot vouch for is asked."""

    def setUp(self):
        self.s = st.new_state()
        tick(self.s, 0, BAT0=bat(model=MODEL))
        registry.assign(self.s, "BAT0", "Alpha", new=True)
        tick(self.s, 120, BAT0=bat(model=MODEL))

    def insert(self, **kw):
        for i in range(registry.DEFER_SAMPLES + 2):
            tick(self.s, 240 + 120 * i, BAT0=bat(model=MODEL), BAT1=bat(**kw))

    def test_plausibility(self):
        self.assertTrue(registry.plausible_dell_eppid(GENUINE, MODEL))
        self.assertFalse(registry.plausible_dell_eppid(CLONE, "DELL NY5PG"))
        self.assertFalse(
            registry.plausible_dell_eppid(GENUINE, "DELL NY5PG")
        )  # another pack's part
        self.assertFalse(registry.plausible_dell_eppid(GENUINE, None))
        self.assertFalse(registry.plausible_dell_eppid("CN0XX", MODEL))

    def test_a_new_genuine_pack_is_named_without_asking(self):
        tick(self.s, 240, BAT0=bat(model=MODEL), BAT1=bat(eppid=GENUINE, model=MODEL))
        self.assertEqual(self.s["pending"], {})  # held back on the first sample
        tick(self.s, 360, BAT0=bat(model=MODEL), BAT1=bat(eppid=GENUINE, model=MODEL))
        self.assertEqual(registry.open_tenure(self.s, "BAT1")["pack"], "Bravo")
        self.assertEqual(self.s["packs"]["Bravo"]["fingerprint"], GENUINE)
        self.assertEqual(self.s["pending"], {})
        self.assertTrue(
            any("pack rename Bravo" in e["detail"] for e in self.s["events"])
        )

    def test_names_skip_any_name_in_use_including_retired(self):
        tick(self.s, 240, BAT0=bat(model=MODEL))
        registry.note_absent(self.s, "BAT1", 200.0)
        self.s["packs"]["Bravo"] = dict(
            self.s["packs"]["Alpha"], label="Bravo", retired=True, fingerprint=None
        )
        self.insert(eppid=GENUINE, model=MODEL)
        self.assertEqual(registry.open_tenure(self.s, "BAT1")["pack"], "Charlie")

    def test_a_clone_is_asked_about(self):
        self.insert(eppid=CLONE, model="DELL NY5PG")
        self.assertIn("BAT1", self.s["pending"])
        self.assertEqual(len(self.s["packs"]), 1)

    def test_a_pack_without_eppid_is_asked_at_once(self):
        tick(self.s, 240, BAT0=bat(model=MODEL), BAT1=bat(eppid=None, model=MODEL))
        self.assertIn("BAT1", self.s["pending"])

    def test_a_wrong_automatic_name_is_fixed_by_hand(self):
        self.insert(eppid=GENUINE, model=MODEL)
        registry.rename_pack(self.s, "Bravo", "Delta")
        self.assertEqual(registry.open_tenure(self.s, "BAT1")["pack"], "Delta")
        self.assertEqual(self.s["packs"]["Delta"]["fingerprint"], GENUINE)

    def test_a_benched_pack_with_no_fingerprint_is_asked_about_not_registered(self):
        # Bravo is a known pack on the bench whose ePPID was never learned (its
        # identity read failed earlier). A genuine pack going in could be Bravo,
        # so naming it a brand-new pack would invent a phantom.
        tick(self.s, 240, BAT0=bat(model=MODEL))
        registry.note_absent(self.s, "BAT1", 200.0)
        self.s["packs"]["Bravo"] = dict(
            self.s["packs"]["Alpha"],
            label="Bravo",
            fingerprint=None,
            identity_unreadable=True,
        )
        self.insert(eppid=GENUINE, model=MODEL)
        self.assertEqual(sorted(self.s["packs"]), ["Alpha", "Bravo"])
        self.assertIn("BAT1", self.s["pending"])

    def test_a_known_pack_is_never_registered_twice(self):
        registry.note_absent(self.s, "BAT0", 200.0)
        for i in range(4):
            tick(self.s, 240 + 120 * i, BAT1=bat(model=MODEL))  # Alpha moved to BAT1
        self.assertEqual(registry.open_tenure(self.s, "BAT1")["pack"], "Alpha")
        self.assertEqual(sorted(self.s["packs"]), ["Alpha"])


class Clones(unittest.TestCase):
    """Packs that report one shared identity: the signature of counterfeit or
    third-party packs, and what the tool's first two packs did."""

    def test_two_packs_reading_the_same_become_unreadable(self):
        s = st.new_state()
        tick(s, 0, BAT0=bat())
        registry.assign(s, "BAT0", "A", new=True)
        tick(s, 120, BAT0=bat())
        self.assertEqual(s["packs"]["A"]["fingerprint"], EPPID_X)
        tick(s, 240, BAT0=bat(), BAT1=bat())  # its twin arrives
        registry.assign(s, "BAT1", "B", new=True)
        for i in range(2, registry.TWIN_SAMPLES):
            tick(s, 240 + 120 * i, BAT0=bat(), BAT1=bat())
        self.assertFalse(s["packs"]["A"].get("identity_unreadable"))
        tick(s, 240 + 120 * registry.TWIN_SAMPLES, BAT0=bat(), BAT1=bat())
        for name in ("A", "B"):
            self.assertIsNone(s["packs"][name]["fingerprint"], name)
            self.assertTrue(s["packs"][name]["identity_unreadable"], name)
        warn = [e["detail"] for e in s["events"] if e["kind"] == "warning"]
        self.assertTrue(any("counterfeit" in w for w in warn), warn)

    def test_mirrored_samples_never_condemn_packs_known_apart(self):
        # Measured 2026-09-29 and 2026-10-02: BAT1 read BAT0's ePPID for two
        # samples, and at the old two-sample rule three genuine packs were
        # marked clones. Packs already learned as different are being misread.
        s = st.new_state()
        tick(s, 0, BAT0=bat(), BAT1=bat(eppid=EPPID_Y))
        registry.assign(s, "BAT0", "Alpha", new=True)
        registry.assign(s, "BAT1", "Bravo", new=True)
        tick(s, 120, BAT0=bat(), BAT1=bat(eppid=EPPID_Y))
        for i in range(2, 2 + 2 * registry.TWIN_SAMPLES):
            tick(s, 120 * i, BAT0=bat(), BAT1=bat())
        for name, fp in (("Alpha", EPPID_X), ("Bravo", EPPID_Y)):
            self.assertFalse(s["packs"][name]["identity_unreadable"], name)
            self.assertEqual(s["packs"][name]["fingerprint"], fp, name)
        self.assertFalse([e for e in s["events"] if e["kind"] == "warning"])

    def test_a_short_twin_streak_condemns_nobody(self):
        s = st.new_state()
        tick(s, 0, BAT0=bat())
        registry.assign(s, "BAT0", "Alpha", new=True)
        tick(s, 120, BAT0=bat())
        tick(s, 240, BAT0=bat(), BAT1=bat())  # new pack, mirrored
        registry.assign(s, "BAT1", "Charlie", new=True)
        tick(s, 360, BAT0=bat(), BAT1=bat())
        tick(s, 480, BAT0=bat(), BAT1=bat(eppid=EPPID_Z))
        tick(s, 600, BAT0=bat(), BAT1=bat(eppid=EPPID_Z))
        self.assertFalse(s["packs"]["Charlie"]["identity_unreadable"])
        self.assertEqual(s["packs"]["Charlie"]["fingerprint"], EPPID_Z)
        self.assertEqual(s["packs"]["Alpha"]["fingerprint"], EPPID_X)

    def test_packs_the_old_rule_condemned_are_read_again(self):
        s = st.new_state()
        tick(s, 0, BAT0=bat(), BAT1=bat(eppid=EPPID_Y))
        registry.assign(s, "BAT0", "Alpha", new=True)
        registry.assign(s, "BAT1", "Bravo", new=True)
        registry.set_identity(s, "Bravo", "unreadable")  # by hand: stays
        # What 0.7.0 left behind for Alpha: the twin warning and the mark.
        s["packs"]["Alpha"].update(fingerprint=None, identity_unreadable=True)
        registry.add_event(
            s,
            "warning",
            "Alpha reports the same identity (ePPID and serial) "
            "as another pack, which is what counterfeit packs do",
        )
        del s["packs"]["Bravo"]["identity_unreadable_by"]
        del s["identity"]["twin_by_source"]
        tick(s, 120, BAT0=bat(), BAT1=bat(eppid=EPPID_Y))
        tick(s, 240, BAT0=bat(), BAT1=bat(eppid=EPPID_Y))
        self.assertFalse(s["packs"]["Alpha"]["identity_unreadable"])
        self.assertEqual(s["packs"]["Alpha"]["fingerprint"], EPPID_X)
        self.assertTrue(s["packs"]["Bravo"]["identity_unreadable"])
        self.assertEqual(s["packs"]["Bravo"]["identity_unreadable_by"], "hand")
        self.assertIsNone(s["packs"]["Bravo"]["fingerprint"])

    def test_twin_mark_heals_and_can_be_condemned_again(self):
        s = st.new_state()
        tick(s, 0, BAT0=bat(), BAT1=bat(eppid=EPPID_Y))
        registry.assign(s, "BAT0", "A", new=True)
        registry.assign(s, "BAT1", "B", new=True)
        s["packs"]["A"].update(identity_unreadable=True, identity_unreadable_by="twin")
        registry.set_identity(s, "B", "unreadable")
        tick(s, 120, BAT0=bat(), BAT1=bat(eppid=EPPID_Y))
        self.assertFalse(s["packs"]["A"]["identity_unreadable"])
        self.assertIsNone(s["packs"]["A"]["identity_unreadable_by"])
        self.assertEqual(s["packs"]["A"]["fingerprint"], EPPID_X)
        self.assertTrue(s["packs"]["B"]["identity_unreadable"])
        self.assertTrue(
            any("A: identity read again" in e["detail"] for e in s["events"])
        )
        for i in range(registry.TWIN_SAMPLES):
            tick(s, 240 + 120 * i, BAT0=bat(), BAT1=bat())
        self.assertTrue(s["packs"]["A"]["identity_unreadable"])
        self.assertEqual(s["packs"]["A"]["twin_fp"], EPPID_X)
        self.assertIsNone(s["packs"]["A"]["fingerprint"])

    def test_twin_marked_pack_refuses_to_auto_heal_with_same_twin_fp(self):
        # Two clone packs sharing EPPID_X get marked unreadable with twin_fp=EPPID_X.
        # Removing one clone must NOT let the remaining clone auto-heal with EPPID_X.
        s = st.new_state()
        tick(s, 0, BAT0=bat(), BAT1=bat())
        registry.assign(s, "BAT0", "A", new=True)
        registry.assign(s, "BAT1", "B", new=True)
        for i in range(1, registry.TWIN_SAMPLES + 1):
            tick(s, 120 * i, BAT0=bat(), BAT1=bat())
        self.assertTrue(s["packs"]["A"]["identity_unreadable"])
        self.assertEqual(s["packs"]["A"]["twin_fp"], EPPID_X)
        # B leaves; A is alone still reporting the same twin_fp -> must stay unreadable.
        base = 120 * (registry.TWIN_SAMPLES + 2)
        tick(s, base, BAT0=bat())
        tick(s, base + 120, BAT0=bat())
        self.assertTrue(s["packs"]["A"]["identity_unreadable"])
        self.assertIsNone(s["packs"]["A"]["fingerprint"])
        # If A later reports a genuinely distinct ePPID != twin_fp, it may heal.
        tick(s, base + 240, BAT0=bat(eppid=EPPID_Z))
        tick(s, base + 360, BAT0=bat(eppid=EPPID_Z))
        self.assertFalse(s["packs"]["A"]["identity_unreadable"])
        self.assertEqual(s["packs"]["A"]["fingerprint"], EPPID_Z)

    def test_known_identity_suppresses_mirror_wear_and_tenure_change(self):
        for charge, full in ((4500000, DESIGN), (100000, DESIGN), (2300000, 4500000)):
            with self.subTest(charge=charge, full=full):
                s = st.new_state()
                tick(s, 0, BAT1=bat())
                registry.assign(s, "BAT1", "A", new=True)
                tick(s, 120, BAT1=bat())
                t = registry.open_tenure(s, "BAT1")
                before = (t["charge_uah"], t["discharge_uah"], t["soc_hours"])
                tick(s, 240, BAT1=bat(charge=charge, full=full))
                self.assertIs(registry.open_tenure(s, "BAT1"), t)
                self.assertEqual(
                    (t["charge_uah"], t["discharge_uah"], t["soc_hours"]), before
                )
                self.assertEqual(t["last_charge_uah"], charge)
                self.assertEqual(t["last_charge_full_uah"], full)
                self.assertNotIn("BAT1", s["pending"])

    def test_known_identity_suppresses_both_ticks_of_mirror_glitch(self):
        s = st.new_state()
        tick(s, 0, BAT1=bat())
        registry.assign(s, "BAT1", "A", new=True)
        tick(s, 120, BAT1=bat())
        self.assertEqual(s["packs"]["A"]["fingerprint"], EPPID_X)
        t = registry.open_tenure(s, "BAT1")
        before = (t["charge_uah"], t["discharge_uah"], t["soc_hours"])
        for ts, charge in ((135, 4500000), (150, 2300000)):
            tick(s, ts, BAT1=bat(charge=charge))
            self.assertIs(registry.open_tenure(s, "BAT1"), t)
            self.assertEqual(
                (t["charge_uah"], t["discharge_uah"], t["soc_hours"]), before
            )
            self.assertEqual(s["pending"], {})
        tick(s, 165, BAT1=bat(charge=2299000))
        self.assertIs(registry.open_tenure(s, "BAT1"), t)
        self.assertEqual(t["discharge_uah"], before[1] + 1000)
        self.assertEqual(s["pending"], {})

    def test_unreadable_pack_never_learns_or_claims(self):
        s = st.new_state()
        tick(s, 0, BAT0=bat())
        registry.assign(s, "BAT0", "A", new=True)
        registry.set_identity(s, "A", "unreadable")
        tick(s, 120, BAT0=bat())
        self.assertIsNone(s["packs"]["A"]["fingerprint"])
        registry.note_absent(s, "BAT0", 200.0)
        for i in range(registry.DEFER_SAMPLES + 1):
            tick(s, 240 + 120 * i, BAT0=bat())
        self.assertIn("BAT0", s["pending"])  # asked, never assumed

    def test_forget_relearns(self):
        s = st.new_state()
        tick(s, 0, BAT0=bat())
        registry.assign(s, "BAT0", "A", new=True)
        registry.set_identity(s, "A", "unreadable")
        registry.set_identity(s, "A", "forget")
        self.assertFalse(s["packs"]["A"]["identity_unreadable"])
        tick(s, 120, BAT0=bat())
        self.assertEqual(s["packs"]["A"]["fingerprint"], EPPID_X)

    def test_packs_without_eppid_behave_as_before(self):
        s = st.new_state()
        tick(s, 0, BAT0=bat(eppid=None))
        registry.assign(s, "BAT0", "A", new=True)
        tick(s, 120, BAT0=bat(eppid=None))
        self.assertIsNone(s["packs"]["A"].get("fingerprint"))
        self.assertEqual(registry.identity_state(s["packs"]["A"]), "asked")


class SysfsRead(unittest.TestCase):
    def test_sample_carries_eppid_and_serial(self):
        from tests.fakesys import FakeSys

        with tempfile.TemporaryDirectory() as d:
            fs = FakeSys(d)
            fs.bat("BAT0")
            fs._w("class/power_supply/BAT0/eppid", EPPID_X)
            fs._w("class/power_supply/BAT0/serial_number", "101")
            import importlib

            os.environ["DBB_SYSFS_ROOT"] = d
            try:
                from dbb import sysfs

                importlib.reload(sysfs)
                v = sysfs.sample_all()["bats"]["BAT0"]
            finally:
                del os.environ["DBB_SYSFS_ROOT"]
                importlib.reload(sysfs)
        self.assertEqual((v["eppid"], v["serial"]), (EPPID_X, "101"))

    def test_identity_never_reaches_the_sample_log(self):
        self.assertNotIn("eppid", st.CSV_FIELDS)
        self.assertNotIn("serial", st.CSV_FIELDS)


if __name__ == "__main__":
    unittest.main()

"""--mode detector-check: a trained detector flags every frame, and Ember checks each frame's flags in one request."""
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from PIL import Image

import ledger
import open_water_search
from flag_check import read_checks
from simulated_ember import refuse_network

# Frame 0: a flag on a person and a flag on a rock. Frame 1: nothing flagged. Frame 2: one flag Ember cannot read.
DETECTOR_BOXES = [
    dict(frame="second-00000", width=600, height=300, boxes=[
        [90, 40, 110, 60, 0.4, 0], [400, 200, 420, 220, 0.7, 0], [10, 10, 40, 40, 0.9, 1]]),
    dict(frame="second-00001", width=600, height=300, boxes=[]),
    dict(frame="second-00002", width=600, height=300, boxes=[[300, 150, 320, 170, 0.5, 0]]),
]


class ScriptedEmber:
    """Answers each frame's check from a script keyed by how many crops it carries: 2 crops get a dismissal of the
    first (the rock, more confident to the detector) and a keep of the second, and 1 crop gets an unreadable answer."""

    limits = None

    def __init__(self):
        self.requests = []

    def count(self, body):
        return 400

    def generate(self, body):
        self.requests.append(body)
        crops = sum(1 for part in body["input"][0]["content"] if part["type"] == "input_image")
        if crops == 2:
            text = json.dumps({"crops": [dict(crop=1, person=False, confidence=0.9, what="dark rock"),
                                         dict(crop=2, person=True, confidence=0.95, what="person floating on back")]})
        else:
            text = "not json"
        return {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
                "usage": {"input_tokens": 400, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 60}}


def write_frames(folder):
    folder.mkdir()
    for second in range(3):
        Image.new("RGB", (600, 300), (30, 60, 70)).save(folder / f"second-{second:05}.jpg")
    return folder


class DetectorVerdictTest(unittest.TestCase):
    def test_only_completed_responses_with_one_valid_verdict_per_crop_are_accepted(self):
        rock = dict(crop=1, person=False, confidence=0.8, what="rock")
        swimmer = dict(crop=2, person=True, confidence=0.9, what="swimmer")

        def reply(crops, status="completed"):
            return {"status": status, "output": [{"content": [
                {"type": "output_text", "text": json.dumps({"crops": crops})}]}]}

        self.assertEqual(read_checks(reply([swimmer, rock]), 2),
                         [(False, 0.8, "rock"), (True, 0.9, "swimmer")])
        invalid = [[rock, rock], [rock], [rock, dict(swimmer, person="false")],
                   [rock, dict(swimmer, confidence=float("nan"))], [rock, dict(swimmer, crop=3)]]
        for crops in invalid:
            with self.subTest(crops=crops):
                self.assertIsNone(read_checks(reply(crops), 2))
        self.assertIsNone(read_checks(reply([rock, swimmer], status="incomplete"), 2))


class DetectorCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = TemporaryDirectory()
        root = Path(cls.folder.name)
        cls.out = root / "results"
        cls.ember = ScriptedEmber()
        cls.detected = []
        printed = io.StringIO()
        with redirect_stdout(printed), refuse_network():
            # No --mode: detector-check is the default.
            open_water_search.main([str(write_frames(root / "flight")), "--out", str(cls.out)],
                                   cls.ember, detect=lambda frames: cls.detected.append(frames) or DETECTOR_BOXES)
        cls.printed = printed.getvalue()
        cls.record = json.loads((cls.out / "search-record.json").read_text())

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_detector_check_is_the_default_mode(self):
        self.assertEqual(self.record["settings"]["mode"], "detector-check")
        self.assertEqual(self.record["settings"]["detector"]["device"], "auto")

    def test_one_request_per_flagged_frame_carrying_every_swimmer_flag(self):
        self.assertEqual(len(self.ember.requests), 2)
        self.assertEqual(self.ember.requests[0]["text"]["format"]["name"], "checks")
        self.assertEqual(json.loads((self.out / "detector-boxes.json").read_text()), DETECTOR_BOXES)
        self.assertEqual(len(self.detected), 1)

    def test_only_flags_ember_keeps_become_sightings_with_its_words(self):
        sightings = self.record["sightings"]
        self.assertEqual([(s["frame"], s["x"], s["y"], s["confidence"], s["what"]) for s in sightings],
                         [("second-00000", 100, 50, 0.95, "person floating on back")])
        self.assertEqual(sightings[0]["tile"], 0)

    def test_dismissed_and_unreadable_flags_stay_in_the_search_record(self):
        timeline = {frame["frame"]: frame for frame in self.record["coverage_timeline"]}
        self.assertEqual([(f["status"], f.get("what")) for f in timeline["second-00000"]["flags"]],
                         [("dismissed", "dark rock"), ("kept", "person floating on back")])
        self.assertEqual(timeline["second-00001"]["flags"], [])
        self.assertEqual([f["status"] for f in timeline["second-00002"]["flags"]], ["unreadable"])
        self.assertNotIn("tiles", timeline["second-00000"])

    def test_handoff_message_carries_embers_words_and_what_it_dismissed(self):
        message = self.record["possible_people"][0]["handoff_message"]
        self.assertIn('Ember described it as "person floating on back"', message)
        self.assertIn("The detector flagged 2 spots in that frame, and Ember kept 1 and dismissed 1.", message)
        self.assertIn(message, self.printed)

    def test_live_view_prints_each_verdict_in_embers_words(self):
        self.assertIn('second-00000: 2 detector flags: dismiss 0.90 "dark rock" · keep 0.95 "person floating on back"',
                      self.printed)
        self.assertIn("detector: 3 flags in 2 of 3 frames", self.printed)

    def test_report_lists_the_dismissed_flags_for_a_reviewer_to_reopen(self):
        report = (self.out / "report.html").read_text()
        self.assertIn("Flags Ember dismissed", report)
        self.assertIn("Ember: “dark rock”", report)
        self.assertTrue((self.out / "crops" / "second-00000-flag1.jpg").exists())

    def test_every_possible_person_gets_a_crew_reply_file_linked_from_the_report(self):
        self.assertEqual(sorted(path.name for path in (self.out / "handoffs").iterdir()), ["handoff-1.html"])
        page = (self.out / "handoffs" / "handoff-1.html").read_text()
        self.assertIn('"pin": [100.0, 50.0], "box": [90, 40, 110, 60]', page)
        self.assertIn('href="handoffs/handoff-1.html"', (self.out / "report.html").read_text())
        self.assertIn(f"Crew reply files, one per possible person: {self.out / 'handoffs'}", self.printed)

    def test_a_detector_failure_stops_the_run_before_any_ember_call(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            ember = ScriptedEmber()

            def broken(frames):
                raise SystemExit("The detector failed")

            with self.assertRaises(SystemExit), refuse_network():
                open_water_search.main([str(write_frames(root / "flight")), "--out", str(root / "results"),
                                        "--mode", "detector-check"], ember, detect=broken)
            self.assertEqual(ember.requests, [])
            self.assertFalse((root / "results").exists())


class SpendingLedger(unittest.TestCase):
    """A paid run reserves its whole --budget in the shared ledger and settles what it spent when it ends."""

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.file = self.root / "ledger.json"
        environment = mock.patch.dict(os.environ, OPEN_WATER_SEARCH_LEDGER=str(self.file), MODEL_API_KEY="test")
        environment.start()
        self.addCleanup(environment.stop)
        self.embers = []
        # The paid path builds its own Ember. Swap in the scripted one, with the network refused.
        paid = mock.patch.object(open_water_search, "Ember", lambda: self.embers.append(ScriptedEmber()) or self.embers[-1])
        paid.start()
        self.addCleanup(paid.stop)

    def open_ledger(self, cap, spent):
        with redirect_stdout(io.StringIO()):
            ledger.main(["init", "--cap", cap, "--spent", spent, "--note", "test opening"])

    def paid_run(self, budget, detect=lambda frames: DETECTOR_BOXES, name="results"):
        printed = io.StringIO()
        with redirect_stdout(printed), refuse_network():
            open_water_search.main([str(write_frames(self.root / (name + "-flight"))), "--out", str(self.root / name),
                                    "--budget", budget], detect=detect)
        return printed.getvalue()

    def test_a_paid_run_settles_what_it_spent_and_releases_the_rest(self):
        self.open_ledger("10", "2.49")
        printed = self.paid_run("0.05")
        saved = json.loads(self.file.read_text())
        run = saved["runs"][0]
        spent = ledger.spent_in(self.root / "results")
        self.assertGreater(spent, 0)
        self.assertEqual((run["reserved_nanodollars"], run["spent_nanodollars"]), (50_000_000, spent))
        self.assertEqual(ledger.totals(saved), dict(spent=2_490_000_000 + spent, held=0,
                                                    remaining=7_510_000_000 - spent))
        self.assertIn("Spending ledger: $2.49 spent of the $10.00 cap", printed)

    def test_a_budget_over_what_remains_is_refused_before_any_call(self):
        self.open_ledger("2.50", "2.49")
        with self.assertRaises(SystemExit) as refused:
            self.paid_run("0.05")
        self.assertIn("more than the $0.01 left under the $2.50 cap", str(refused.exception))
        self.assertEqual(self.embers[0].requests, [])
        self.assertEqual(json.loads(self.file.read_text())["runs"], [])
        self.assertFalse((self.root / "results").exists())

    def test_a_run_that_fails_before_ember_settles_at_zero(self):
        self.open_ledger("10", "2.49")

        def broken(frames):
            raise SystemExit("The detector failed")

        with self.assertRaises(SystemExit):
            self.paid_run("0.05", detect=broken)
        run = json.loads(self.file.read_text())["runs"][0]
        self.assertEqual(run["spent_nanodollars"], 0)

    def test_without_a_ledger_file_the_run_is_limited_only_by_its_budget(self):
        printed = self.paid_run("0.05")
        self.assertIn("No spending ledger at", printed)
        self.assertFalse(self.file.exists())

    def test_a_run_with_its_own_api_leaves_the_ledger_untouched(self):
        self.open_ledger("10", "2.49")
        before = self.file.read_text()
        with redirect_stdout(io.StringIO()), refuse_network():
            open_water_search.main([str(write_frames(self.root / "flight")), "--out", str(self.root / "results")],
                                   ScriptedEmber(), detect=lambda frames: DETECTOR_BOXES)
        self.assertEqual(self.file.read_text(), before)

    def test_settle_releases_a_run_that_stopped_before_it_could_settle_itself(self):
        self.open_ledger("10", "2.49")
        out = self.root / "killed"
        ledger.reserve(50_000_000, out)
        out.mkdir()
        (out / "calls.jsonl").write_text(json.dumps(dict(paid_nanodollars=40_000)) + "\n")
        self.assertEqual(ledger.totals(json.loads(self.file.read_text()))["held"], 50_000_000)
        with redirect_stdout(io.StringIO()):
            ledger.main(["settle", str(out)])
        self.assertEqual(ledger.totals(json.loads(self.file.read_text())),
                         dict(spent=2_490_040_000, held=0, remaining=7_509_960_000))


if __name__ == "__main__":
    unittest.main()

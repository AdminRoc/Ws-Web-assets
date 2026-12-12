"""Verify the retained release only after producer failure."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import item_release_hold as hold


class ItemReleaseHoldTests(unittest.TestCase):
    def setUp(self):
        self.drops = b"previous table"
        self.active = {"generation": "42", "assets_revision": "a" * 40, "snapshot": {"slot": "b"}}
        self.payloads = {"drops-index.json": self.drops, "wm-items.json": b"catalog"}

    def test_one_input_always_reaches_core_and_failed_delivery_is_audited(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/build-wm-data.yml").read_text(encoding="utf-8")
        self.assertNotIn("input_check", workflow)
        self.assertIn('DROPTABLE_HTML="$RUNNER_TEMP/droptables.html"', workflow)
        self.assertEqual(workflow.count("item_release_hold.py --input"), 0)
        self.assertIn("steps.producer.outcome == 'failure'", workflow)
        self.assertIn("run: python3 -B .github/scripts/item_release_hold.py", workflow)

    def test_no_receipt_before_both_public_files_and_all_active_bytes_match(self):
        with (patch.object(hold.pub, "current_pointer", return_value=self.active),
              patch.object(hold.pub, "read_pinned_payloads", return_value=(self.active, self.payloads)),
              patch.object(hold.pub, "verify_current_snapshot") as verify,
              patch.object(hold.site, "check_once", return_value=[]) as check,
              patch.object(hold.pub, "stage_snapshot") as write):
            receipt = hold.verify_serving()
            self.assertIn(self.active["assets_revision"], receipt)
            self.assertEqual(set(check.call_args.args[0]), set(hold.site.ARTIFACTS))
            verify.assert_called_once_with(self.active, self.payloads)
            check.return_value = ["wm-items.json"]
            with self.assertRaises(SystemExit):
                hold.verify_serving()
            check.return_value = []
            verify.side_effect = hold.pub.ActiveSnapshotDamage("missing shard")
            with self.assertRaises(hold.pub.ActiveSnapshotDamage):
                hold.verify_serving()
            write.assert_not_called()

    def test_missing_pointer_and_release_drift_stop_the_receipt(self):
        for pointer in (None, {**self.active, "generation": ""}, {**self.active, "release_id": "other"}):
            with (self.subTest(pointer=pointer), patch.object(hold.pub, "current_pointer", return_value=pointer),
                  patch.object(hold.pub, "read_pinned_payloads", return_value=(self.active, self.payloads)),
                  patch.object(hold.site, "check_once", side_effect=AssertionError),
                  self.assertRaises(SystemExit)):
                hold.verify_serving()

"""Known DE input quarantine must never authorize publication or hide a new loss."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import item_release_hold as hold


class ItemReleaseHoldTests(unittest.TestCase):
    def setUp(self):
        self.drops = b"previous table"
        self.raw = b"reviewed conflict"
        self.pair = (hold.pub.sha(self.raw), hold.pub.sha(self.drops), hold.pub.sha(b"policy"))
        self.active = {"generation": "42", "assets_revision": "a" * 40, "snapshot": {"slot": "b"}}
        self.payloads = {"drops-index.json": self.drops, "wm-items.json": b"catalog"}

    def test_only_exact_reviewed_input_and_base_defer_production(self):
        with patch.object(hold, "REVIEWED_CONFLICT", self.pair):
            self.assertTrue(hold.known_conflict(self.raw, self.drops, b"policy"))
            self.assertFalse(hold.known_conflict(self.raw + b"x", self.drops, b"policy"))
            self.assertFalse(hold.known_conflict(self.raw, self.drops + b"x", b"policy"))
            self.assertFalse(hold.known_conflict(self.raw, self.drops, b"policy changed"))

    def test_no_receipt_before_both_public_files_and_all_active_bytes_match(self):
        with (patch.object(hold.pub, "current_pointer", return_value=self.active),
              patch.object(hold.pub, "read_pinned_payloads", return_value=(self.active, self.payloads)),
              patch.object(hold.pub, "verify_current_snapshot") as verify,
              patch.object(hold.site, "check_once", return_value=[]) as check,
              patch.object(hold.pub, "stage_snapshot") as write):
            receipt = hold.verify_serving(self.pair[1])
            self.assertIn(self.active["assets_revision"], receipt)
            self.assertEqual(set(check.call_args.args[0]), set(hold.site.ARTIFACTS))
            verify.assert_called_once_with(self.active, self.payloads)
            check.return_value = ["wm-items.json"]
            with self.assertRaises(SystemExit):
                hold.verify_serving(self.pair[1])
            check.return_value = []
            with self.assertRaises(SystemExit):
                hold.verify_serving("0" * 64)
            verify.side_effect = hold.pub.ActiveSnapshotDamage("missing shard")
            with self.assertRaises(hold.pub.ActiveSnapshotDamage):
                hold.verify_serving(self.pair[1])
            write.assert_not_called()

    def test_missing_pointer_and_release_drift_stop_the_hold(self):
        for pointer in (None, {**self.active, "generation": ""}, {**self.active, "release_id": "other"}):
            with (self.subTest(pointer=pointer), patch.object(hold.pub, "current_pointer", return_value=pointer),
                  patch.object(hold.pub, "read_pinned_payloads", return_value=(self.active, self.payloads)),
                  patch.object(hold.site, "check_once", side_effect=AssertionError),
                  self.assertRaises(SystemExit)):
                hold.verify_serving(self.pair[1])

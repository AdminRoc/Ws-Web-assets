import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github" / "scripts"))
import harvest_icons as icons


class ReviewedIconTests(unittest.TestCase):
    def test_release_requires_review_even_if_manifest_was_edited_directly(self):
        approved = {"New Name": self.approval}
        baseline = icons.icon_identity(self.root, json.loads(self.original))
        self.file.write_bytes(self.image)
        icons.apply_review(self.root, approved, set(approved))
        with self.assertRaisesRegex(ValueError, "baseline"):
            icons.verify_release(self.root, {}, baseline)
        icons.verify_release(self.root, approved, baseline)
        (self.folder / "Existing.png").write_bytes(self.image + b"unexpected")
        with self.assertRaisesRegex(ValueError, "baseline"):
            icons.verify_release(self.root, approved, baseline)

    def test_duplicate_review_and_unapproved_wiki_name_fail(self):
        with self.assertRaises(ValueError):
            icons.read_mapping(b'{"x":1,"x":2}')
        wiki = self.root / "wiki.json"
        wiki.write_text('{"Unknown":"https://wiki.warframe.com/images/Guess.png"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Wiki"):
            icons.verify_wiki(wiki)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "icons"
        self.folder.mkdir()
        self.original = b'{ "Already there": "icons/Existing.png" }\n'
        self.manifest = self.root / "manifest.json"
        self.manifest.write_bytes(self.original)
        self.image = (ROOT / "icons" / "Distilled_Lashali.png").read_bytes()
        (self.folder / "Existing.png").write_bytes(self.image)
        self.approval = {"path": "icons/New_Name.png", "sha256": hashlib.sha256(self.image).hexdigest()}
        self.file = self.folder / "New_Name.png"

    def test_no_approval_never_queries_or_publishes(self):
        self.file.write_bytes(self.image)
        with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected network")):
            icons.apply_review(self.root, {}, {"New Name"})
        self.assertEqual(self.manifest.read_bytes(), self.original)

    def test_incomplete_or_unverified_batch_preserves_bytes(self):
        for bad in [None, b"", b"<html>" * 150, self.image[:80], self.image + b"changed"]:
            with self.subTest(size=len(bad) if bad is not None else None):
                if bad is not None:
                    self.file.write_bytes(bad)
                approval = self.approval.copy()
                if bad is not None and len(bad) < len(self.image):
                    approval["sha256"] = hashlib.sha256(bad).hexdigest()
                with self.assertRaises((OSError, ValueError)):
                    icons.apply_review(self.root, {"New Name": approval}, {"New Name"})
                self.assertEqual(self.manifest.read_bytes(), self.original)

    def test_approved_bytes_are_bound_to_precise_names_paths_and_formats(self):
        self.file.write_bytes(self.image)
        (self.folder / "New_Name.jpg").write_bytes(self.image)
        for key, path in [("Unknown", "icons/New_Name.png"), ("New Name", "icons/../Existing.png"),
                          ("New Name", "icons/new_name.png"), ("New Name", "icons/New_Name.jpg"),
                          ("Already there", "icons/New_Name.png")]:
            with self.subTest(key=key, path=path), self.assertRaises(ValueError):
                icons.apply_review(self.root, {key: dict(self.approval, path=path)}, {"New Name", "Already there"})
            self.assertEqual(self.manifest.read_bytes(), self.original)

    def test_exact_review_allows_explicit_shared_image_and_retries(self):
        self.file.write_bytes(self.image)
        approvals = {"New Name": self.approval, "Family Blueprint": dict(self.approval, path="icons/Existing.png")}
        icons.apply_review(self.root, approvals, set(approvals))
        actual = self.manifest.read_bytes()
        self.assertEqual(json.loads(actual), {"Already there": "icons/Existing.png",
                                            "Family Blueprint": "icons/Existing.png", "New Name": "icons/New_Name.png"})
        icons.apply_review(self.root, approvals, set(approvals))
        self.assertEqual(self.manifest.read_bytes(), actual)

    def test_failed_second_entry_never_commits_first(self):
        self.file.write_bytes(self.image)
        approvals = {"New Name": self.approval, "Missing": dict(self.approval, path="icons/Missing.png")}
        with self.assertRaises((OSError, ValueError)):
            icons.apply_review(self.root, approvals, set(approvals))
        self.assertEqual(self.manifest.read_bytes(), self.original)

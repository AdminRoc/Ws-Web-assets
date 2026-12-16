"""No network, real Git commits and a local bare destination only."""
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import assets_item_batch as batch


class SearchCoverageTests(unittest.TestCase):
    def test_pinyin_retains_legacy_readings_and_rejects_empty_replacements(self):
        previous = {"A": ["ti"]}
        self.assertEqual(batch.retain_search_keys(previous, {"B": ["bei"]}),
                         {"A": ["ti"], "B": ["bei"]})
        for invalid in ({}, {"A": []}, {"A": [""]}, {"A": ["123"]}):
            with self.assertRaises(SystemExit):
                batch.retain_search_keys(previous, invalid)


class DirectReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "local"
        self.root.mkdir()
        self.remote = Path(tmp.name) / "public.git"
        self.git("init", "-q", "-b", "main")
        self.git("init", "--bare", "-q", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.git("config", "user.name", "fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "commit.gpgsign", "false")
        for name in ("item-artifact-contract.json", "manifest.json", ".gitattributes"):
            shutil.copyfile(ROOT / name, self.root / name)
        shutil.copytree(ROOT / "data/item", self.root / "data/item")
        self.git("add", ".")
        self.git("commit", "-qm", "verified prior release")
        self.git("push", "-q", "origin", "main")
        self.base = self.git("rev-parse", "HEAD")
        self.path = self.root / "data/item/item-i18n-harvest.json"
        self.manifest = self.root / "data/item/item-release.json"

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root).decode().strip()

    def change(self):
        self.path.write_bytes(json.dumps({**json.loads(self.path.read_bytes()), "fixture": "test"}).encode())

    def test_release_and_only_the_allowed_data_move_together(self):
        self.change()
        head = batch.prepare(self.root, "translations", self.base)
        self.assertEqual(head, self.git("rev-parse", "HEAD"))
        self.assertEqual(set(self.git("diff", "--name-only", self.base).splitlines()),
                         {batch.RELEASE, "data/item/item-i18n-harvest.json"})
        release = json.loads(self.manifest.read_bytes())
        self.assertEqual(release["artifacts"]["item-i18n-harvest"]["sha256"],
                         hashlib.sha256(self.path.read_bytes()).hexdigest())
        batch.push(self.root, self.base, head)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").split()[0], head)
        self.assertIsNone(batch.prepare(self.root, "translations", head))

    def test_stale_remote_and_lost_push_receipt(self):
        self.change()
        head = batch.prepare(self.root, "translations", self.base)
        self.git("push", "-q", "origin", "main")
        with self.assertRaises(SystemExit):
            batch.push(self.root, self.base, head)
        with patch.object(batch, "send_commit", side_effect=subprocess.TimeoutExpired("git", 20)) as send, \
             patch.object(batch, "remote_head", side_effect=[self.base, head]):
            batch.push(self.root, self.base, head)
            send.assert_called_once()
        with patch.object(batch, "send_commit", return_value=1) as send, \
             patch.object(batch, "remote_head", side_effect=[self.base, self.base]), self.assertRaises(SystemExit):
            batch.push(self.root, self.base, head)
        send.assert_called_once()

    def test_main_site_and_ambiguous_push_urls_are_forbidden(self):
        env = {"GITHUB_REPOSITORY": batch.publisher.REPOSITORY, "GITHUB_REF": "refs/heads/main"}
        with patch.object(batch, "os", SimpleNamespace(environ=env)):
            self.git("remote", "set-url", "--push", "origin", "https://github.com/AdminRoc/Ws-Web")
            with self.assertRaises(SystemExit):
                batch.check_target(self.root)
            self.git("remote", "set-url", "--push", "origin", "https://github.com/AdminRoc/Ws-Web-assets")
            batch.check_target(self.root)
            self.git("remote", "set-url", "--push", "--add", "origin", "https://github.com/AdminRoc/Ws-Web")
            with self.assertRaises(SystemExit):
                batch.check_target(self.root)

    def test_oversize_candidate_stops_before_commit(self):
        self.change()
        with patch.object(batch.publisher, "SLOT_CHUNKS", 1), self.assertRaises(SystemExit):
            batch.prepare(self.root, "translations", self.base)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_unrelated_staged_change_or_wrong_family_blocks_commit(self):
        self.change()
        with self.assertRaises(SystemExit):
            batch.prepare(self.root, "catalog", self.base)
        self.git("add", "data/item/item-i18n-harvest.json")
        with self.assertRaises(SystemExit):
            batch.prepare(self.root, "translations", self.base)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_corrupt_committed_baseline_cannot_be_blessed(self):
        self.change()
        self.git("commit", "-qam", "invalid batch")
        with self.assertRaises(SystemExit):
            batch.prepare(self.root, "translations", self.git("rev-parse", "HEAD"))

    def test_old_main_cannot_replace_assets(self):
        original = self.manifest.read_bytes()
        subprocess.run([sys.executable, "-B", str(ROOT / "tools/sync_item_artifacts.py"),
                        "--source-root", str(self.root / "nonexistent")], cwd=self.root, check=True,
                       stdout=subprocess.PIPE)
        self.assertEqual(self.manifest.read_bytes(), original)

    def test_review_only_noop_does_not_require_a_staged_filename(self):
        for name in ("harvest-drop-table-i18n", "harvest-calamity-i18n"):
            workflow = (ROOT / ".github/workflows" / (name + ".yml")).read_text(encoding="utf-8")
            self.assertLess(workflow.index("if git diff --cached --quiet;"), workflow.index('test "$staged"'))
            self.assertLess(workflow.index('test "$staged"'), workflow.index("git commit"))

    def test_no_main_item_checkout_or_legacy_followup(self):
        folder = ROOT / ".github/workflows"
        for name in ("build-wm-data", "harvest-wm-items-i18n", "harvest-pinyin",
                     "harvest-auction-dicts", "gen-item-names-zh"):
            workflow = (folder / (name + ".yml")).read_text(encoding="utf-8")
            self.assertIn("assets_item_batch.py", workflow)
            if "actions/setup-python" in workflow:
                self.assertLess(workflow.index("actions/setup-python"), workflow.index("pip install"))
            self.assertLess(workflow.index("pip install --disable-pip-version-check"), workflow.index("assets_item_batch.py"))
            self.assertNotIn("Ws-Web.git", workflow)
            self.assertNotIn("git push", workflow)
            self.assertIn("group: ws-web-batch-lock", workflow)
            if "repository: AdminRoc/Ws-Web\n" in workflow:
                self.assertIn(name, ("harvest-pinyin", "gen-item-names-zh"))
                self.assertIn("persist-credentials: false", workflow.split("repository: AdminRoc/Ws-Web\n")[1].split("- name:")[0])
        sync = (folder / "sync-item-kv.yml").read_text(encoding="utf-8")
        self.assertNotIn("git push", sync)
        self.assertNotIn("sync_item_artifacts.py", sync)
        for name in ("sync-item-kv", "harvest-wiki-icons", "harvest-drop-table-i18n", "publish-runtime-data"):
            self.assertNotIn("repository: AdminRoc/Ws-Web\n", (folder / (name + ".yml")).read_text(encoding="utf-8"))

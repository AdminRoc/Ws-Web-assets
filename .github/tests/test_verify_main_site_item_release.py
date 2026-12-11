import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import verify_main_site_item_release as verifier
import publish_item_release_pointer as pointer


def wm_payload(count=1500):
    items = [{"id": f"id-{n}", "slug": f"slug-{n}"} for n in range(count)]
    return json.dumps({"count": count, "items": items}).encode("utf-8")


def drops_payload(count=2000):
    items = {f"item-{n}": [] for n in range(count)}
    return json.dumps({"count": count, "items": items}).encode("utf-8")


class MainSiteItemReleaseTests(unittest.TestCase):
    def test_valid_source_artifacts_pass_structure_checks(self):
        verifier.validate_payload("wm-items.json", wm_payload())
        verifier.validate_payload("drops-index.json", drops_payload())

    def test_duplicate_stable_ids_are_rejected(self):
        payload = json.dumps({
            "count": 1500,
            "items": [{"id": f"id-{n}", "slug": f"slug-{n}"} for n in range(1499)]
            + [{"id": "id-0", "slug": "slug-last"}],
        }).encode("utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate stable IDs"):
            verifier.validate_payload("wm-items.json", payload)

    def test_readback_requires_exact_hash_and_byte_count(self):
        payload = wm_payload()
        expected = {"wm-items.json": (hashlib.sha256(payload).hexdigest(), len(payload))}
        with patch.object(verifier, "fetch", return_value=(200, payload, {}, "")):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(verifier.check_once(expected), [])

        wrong_expected = {"wm-items.json": ("0" * 64, len(payload))}
        with patch.object(verifier, "fetch", return_value=(200, payload, {}, "")):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(verifier.check_once(wrong_expected), ["wm-items.json"])

    def test_dispatch_values_are_validated(self):
        args = SimpleNamespace(
            source_sha="a" * 40,
            wm_sha256="b" * 64,
            wm_bytes=100,
            drops_sha256="c" * 64,
            drops_bytes=200,
        )
        self.assertEqual(len(verifier.parse_expected(args)), 2)
        args.wm_sha256 = "invalid"
        with self.assertRaisesRegex(ValueError, "SHA-256 is malformed"):
            verifier.parse_expected(args)

    def test_a_newer_pair_must_match_both_authoritative_artifacts(self):
        old, new = "a" * 40, "b" * 40
        complete = {"wm-items.json": wm_payload(1501), "drops-index.json": drops_payload(2001)}
        def history():
            return SimpleNamespace(
                latest_descendant=lambda _old, _deadline: new, artifacts=lambda _new, _deadline: complete
            )

        for actual, expected in ((complete, new), ({**complete, "wm-items.json": wm_payload()}, None)):
            self.assertEqual(verifier.verified_successor(old, actual, history(), {}, float("inf")), expected)
        with patch.object(verifier, "GitHistory") as authority:
            self.assertIsNone(verifier.verified_successor(
                old, {"wm-items.json": complete["wm-items.json"]}, authority, {}, float("inf")
            ))
            authority.latest_descendant.assert_not_called()

    def test_authority_uses_the_complete_git_graph(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "authority"
            local = root / "verifier"
            source.mkdir()
            local.mkdir()

            def git(path, *args):
                return subprocess.check_output(
                    ["git", "-C", str(path), *args], stderr=subprocess.DEVNULL, text=True
                ).strip()

            git(source, "init", "-b", "main")
            folder = source / "data/item"
            folder.mkdir(parents=True)
            (folder / "wm-items.json").write_bytes(wm_payload())
            (folder / "drops-index.json").write_bytes(drops_payload())
            git(source, "add", "data/item")
            git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "--allow-empty", "-m", "first release")
            old = git(source, "rev-parse", "HEAD")
            # A real unrelated commit is present on the remote, but never a descendant.
            git(source, "checkout", "--orphan", "other")
            git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "--allow-empty", "-m", "unrelated")
            other = git(source, "rev-parse", "HEAD")
            git(source, "checkout", "main")
            git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "--allow-empty", "-m", "second release")
            new = git(source, "rev-parse", "HEAD")

            with patch.object(verifier, "GIT_REMOTE", source.as_uri()):
                history = verifier.GitHistory(local)
                history.pin_source(old, float("inf"))
                self.assertEqual(history.artifacts(old, float("inf"))["wm-items.json"], wm_payload())
                self.assertEqual(history.latest_descendant(old, float("inf")), new)
                self.assertIsNone(history.latest_descendant(new, float("inf")))
                self.assertEqual(git(local, "rev-parse", "--is-shallow-repository"), "false")
                self.assertIsNone(history.latest_descendant(other, float("inf")))
                with self.assertRaisesRegex(verifier.AuthorityUnavailable, "source commit"):
                    history.latest_descendant("f" * 40, float("inf"))

    def test_shallow_history_cannot_authorize_a_successor(self):
        with tempfile.TemporaryDirectory() as temp:
            history = verifier.GitHistory(Path(temp))
            history.initialized = True
            with patch.object(history, "git", side_effect=["true", "", "true"]):
                with self.assertRaisesRegex(verifier.AuthorityUnavailable, "shallow"):
                    history.latest_descendant("a" * 40, float("inf"))

    def test_git_timeout_reports_unknown_authority(self):
        with tempfile.TemporaryDirectory() as temp:
            history = verifier.GitHistory(Path(temp))
            with patch.object(verifier.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
                with self.assertRaisesRegex(verifier.AuthorityUnavailable, "timeout"):
                    history.latest_descendant("a" * 40, float("inf"))

    def test_unavailable_file_is_not_a_digest_mismatch(self):
        expected = {"wm-items.json": ("0" * 64, 1)}
        for response, marker in (((404, b"", {}, "http"), "unavailable"),
                                 ((0, b"", {}, "timeout"), "timeout")):
            observed = {}
            log = io.StringIO()
            with patch.object(verifier, "fetch", return_value=response), contextlib.redirect_stdout(log):
                self.assertEqual(verifier.check_once(expected, observed), ["wm-items.json"])
            self.assertFalse(observed)
            self.assertIn(marker, log.getvalue())
            self.assertNotIn("byte-mismatch", log.getvalue())

    def test_same_assets_manifest_requires_all_active_shards(self):
        raw = b'{"fixed":"manifest"}'
        active = {"assets_revision": "a" * 40, "snapshot": {"slot": "a", "files": {
            "item-release.json": {"start": 0, "count": 1, "sha256": pointer.sha(raw)}
        }}}
        with patch.object(pointer, "snapshot_file", return_value=raw), patch.object(pointer, "current_pointer", return_value=active):
            pointer.verify_current_snapshot(active, {"item-release.json": raw})
        with patch.object(pointer, "snapshot_file", return_value=b"missing shard"):
            with self.assertRaisesRegex(SystemExit, "bytes differ"):
                pointer.verify_current_snapshot(active, {"item-release.json": raw})


if __name__ == "__main__":
    unittest.main()

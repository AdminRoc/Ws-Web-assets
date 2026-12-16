"""Offline workflow tests. Imports use the same four pinned source roots as CI."""
import hashlib
import json
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import delivery_audit as a
import delivery_jobs as j
import delivery_git as g


def raw(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


class GitEvidence(unittest.TestCase):
    def test_real_git_differentiates_code_only_data_lag_and_wrong_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=tmp).decode().strip()

            git("init", "-q", "-b", "main")
            git("config", "user.name", "test")
            git("config", "user.email", "test@example.invalid")
            git("config", "commit.gpgsign", "false")
            git("config", "core.autocrlf", "false")
            git("config", "uploadpack.allowfilter", "true")
            target = Path(tmp) / "data/item"
            target.mkdir(parents=True)
            doc = raw({"artifacts": {"a": {"bytes": 2}}})
            (target / "item-release.json").write_bytes(doc)
            (target / "a.json").write_bytes(b"{}")
            git("add", "data")
            git("commit", "-qm", "dataset")
            active = git("rev-parse", "HEAD")
            git("commit", "--allow-empty", "-qm", "only code")
            bodies = {"item-release.json": doc, "a.json": b"{}"}
            snap = SimpleNamespace(pointer={"assets_revision": active,
                                   "snapshot": {"files": bodies}}, bodies=bodies)

            def run(cmd, **kw):
                if cmd[1] == "remote":
                    cmd[-1] = Path(tmp).as_uri()
                return subprocess.run(cmd, **kw)

            def verify():
                return g.git_receipt("item", snap, time.monotonic() + 40, run=run)
            self.assertTrue(verify().current)
            (target / "a.json").write_bytes(b"[]")
            git("commit", "-qam", "stale manifest")
            self.assertFalse(verify().current)
            bodies["a.json"] = b"[]"
            with self.assertRaises(g.BrokenRelease):
                verify()
            snap.pointer["assets_revision"] = "f" * 40
            with self.assertRaises(g.Unverified):
                verify()

    def test_in_flight_and_stale_are_distinct(self):
        snap = SimpleNamespace(budget=a.edge.capacity({"x": 17}, 100),
                               bodies={"x": b"1"}, retries=0, pointer={"snapshot": {"slot": "b"}})
        for age, active, problem in [(5, True, False), (4000, True, True), (5, False, True)]:
            report = a.Report()
            a.delivery("item", snap, g.GitReceipt("new", "old", False, 1, age), report, active)
            self.assertEqual(problem, report.failed)

    def test_sizing_rounds_each_file_independently(self):
        self.assertEqual(g.manifest_parts("price", raw({"files": {"a": {"bytes": 524289}},
                         "indexes": {"b": {"bytes": 2}}})), 4)


class Runs(unittest.TestCase):
    def setUp(self):
        self.task = next(task for task in j.JOBS if task.site == "price")
        self.now = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)
        self.run = dict(id=42, run_attempt=2, status="completed", conclusion="success",
                        path=".github/workflows/fetch-snapshots.yml", created_at="2026-12-16T11:30:00Z",
                        head_branch="main")
        self.job = self.make_job(self.task)
        self.api = Mock()

    def make_job(self, task):
        steps = [{"name": names[0], "conclusion": "success", "completed_at": "2026-12-16T11:35:00Z"} for names in task.steps]
        return dict(name=task.name, conclusion="success", steps=steps, run_id=42, run_attempt=2)

    def check(self, total=1):
        self.api.get.side_effect = [{"workflow_runs": [self.run]}, {"jobs": [self.job], "total_count": total}]
        return j.latest(self.task, self.api, self.now)

    def test_latest_attempt_only(self):
        self.assertEqual(self.check()[0], 42)
        self.assertIn("42/attempts/2/jobs", self.api.get.call_args.args[0])
        self.job["run_attempt"] = 1
        with self.assertRaises(g.Unverified):
            self.check()

    def test_guard_noop_then_real_run(self):
        noop = dict(self.run, id=43)
        guard = dict(self.job, conclusion="skipped", run_id=43)
        self.api.get.side_effect = [{"workflow_runs": [noop, self.run]},
                                    {"total_count": 1, "jobs": [guard]},
                                    {"total_count": 1, "jobs": [self.job]}]
        self.assertEqual(j.latest(self.task, self.api, self.now), (42, "executed", False, ["guard"]))

    def test_failed_newer_attempt_cannot_borrow_an_older_success(self):
        failed = dict(self.run, id=43, conclusion="failure")
        self.api.get.side_effect = [{"workflow_runs": [failed, self.run]},
                                    {"total_count": 1, "jobs": [dict(self.job, run_id=43)]}]
        with self.assertRaises(g.BrokenRelease):
            j.latest(self.task, self.api, self.now)

    def test_truncated_evidence(self):
        with self.assertRaises(g.Unverified):
            self.check(2)

    def test_guard_or_pure_publish_cannot_refresh_the_clock(self):
        self.job["conclusion"] = "skipped"
        with self.assertRaises(g.Unverified):
            self.check()
        self.job["conclusion"] = "success"
        self.job["steps"][0]["conclusion"] = "skipped"
        with self.assertRaises(g.Unverified):
            self.check()
        self.job["steps"].append(dict(name="Verify committed release manifest", conclusion="success"))
        self.assertEqual(j.attempt_result(self.task, self.run, [self.job]), "publish-only")
        with self.assertRaises(g.Unverified):
            self.check()

    def test_success_wrapper_cannot_hide_missing_publication_or_old_capture(self):
        self.job["steps"][-1]["conclusion"] = "skipped"
        with self.assertRaises(g.BrokenRelease):
            self.check()
        self.job = self.make_job(self.task)
        self.run["created_at"] = "2026-12-15T10:00:00Z"
        # Fresh retry of an older run is not stale.
        self.assertEqual(self.check()[0], 42)
        self.job["steps"][0]["completed_at"] = "2026-12-15T10:05:00Z"
        with self.assertRaises(g.BrokenRelease):
            self.check()
        self.run["status"] = "queued"
        with self.assertRaises(g.BrokenRelease):
            self.check()

    def test_relic_restoration_is_not_a_new_quote(self):
        task = next(t for t in j.JOBS if t.workflow == "update-data")
        job = self.make_job(task)
        job["steps"].append(dict(name="Restore verified prior prices after an incomplete refresh", conclusion="success"))
        self.assertEqual(j.attempt_result(task, self.run, [job]), "retained-quotes")

    def test_throttle_stops_the_token_but_404_is_isolated(self):
        env = dict(GITHUB_ACTIONS="true", GH_TOKEN="fixture")
        for kind, remaining in (("primary-rate-limit", 0), ("secondary-rate-limit", 0),
                                ("permission", 35), ("unavailable", 35), ("timeout", 35)):
            api = j.Actions(time.monotonic() + 10)
            with patch.object(j, "os", SimpleNamespace(getenv=env.get, environ=env)), \
                    patch.object(j, "bounded_read", side_effect=RuntimeError(kind)), \
                    self.assertRaisesRegex(g.Unverified, kind):
                api.get("repos/AdminRoc/Ws-Web-assets/actions")
            self.assertEqual(api.remaining, remaining)

    def test_site_deadline_prevents_further_requests(self):
        def probe(site, full, fetch):
            return fetch("url", "pointer", 15)

        with patch.object(a.edge, "read_snapshot", side_effect=probe), \
                patch.object(a.edge, "read") as network, \
                patch.object(a.time, "monotonic", side_effect=[100, 196]), self.assertRaises(g.Unverified):
            a.read_live("item")
        network.assert_not_called()

    def test_budget_exhaustion_is_not_success(self):
        api = j.Actions(time.monotonic() + 10)
        api.remaining = 0
        with self.assertRaises(g.Unverified):
            api.get("no-network")


class Capture(unittest.TestCase):
    def fixture(self, partial=False):
        stamp = "2026-12-16T09:00:00Z"
        batch = dict(time=stamp, batch_id="github:42", captured_items=1, planned_items=2 if partial else 1,
                     error_items=0, items={"a": dict(avg=None, count=0, used=0, special=True, total=0)})
        batch["sample_sha256"] = a.price.sample_digest(batch)
        day = "2026-12-16"
        current = lambda **kw: raw(dict(data_revision="42", **kw))
        snap = current(date=day, generated=stamp, batches=[batch])
        ids = {"a": "u", "b": "v"} if partial else {"a": "u"}
        catalog = {k: {} for k in ids}
        catalog["formerly"] = {"wm_deleted": True}
        files = {
            "release-manifest.json": current(today=day),
            "table/latest.json": current(day=day),
            "snapshots/" + day + ".json": snap,
            "meta/latest.json": current(today=day, last_snapshot=stamp, snapshot_batches_today=1,
                                        snapshot_generation=hashlib.sha256(snap).hexdigest()),
            "meta/items.json": current(items=catalog),
            "meta/wm-identities.json": raw(dict(schema_version=1, source="warframe.market/v2/items", items=ids)),
            "meta/item-averages.json": current(source={"captured_at": "2026-12-16T06:00:00Z" if partial else stamp}),
        }
        files.update({"release/"+k+"-index.json": current() for k in ("daily", "series", "snapshots")})
        return SimpleNamespace(pointer={"data_revision": "42"}, bodies=files)

    def test_empty_orders_are_valid_but_a_half_batch_is_not(self):
        self.assertIn("1/1", a.price_quality(self.fixture(), 42))
        with self.assertRaisesRegex(g.BrokenRelease, "partial capture"):
            a.price_quality(self.fixture(True), 42)

    def test_run_id_and_view_identity(self):
        snap = self.fixture()
        with self.assertRaises(g.BrokenRelease):
            a.price_quality(snap, 41)
        snap.bodies["table/latest.json"] = raw({"data_revision": "41"})
        with self.assertRaises(g.BrokenRelease):
            a.price_quality(snap, 42)

    def test_relic_missing_observations_and_all_errors(self):
        def group(states):
            cats = {"a":"x","b":"y"}
            quotes = dict(items={}, generated="2026-12-16T01:00:00Z", categoriesSha256=a.quotes.category_digest(cats),
                          observations={key:dict(state=val, observedAt="2026-12-16T00:00:00Z") for key,val in states.items()})
            return {"prices.json":raw(quotes), "prices-summary.json":raw(a.quotes.summarize_quotes(quotes)),
                    "item-categories.json":raw(cats), "reward-items.json":raw([dict(urlName=k) for k in cats])}
        legitimate = {"a":"insufficient-orders", "b":"error"}
        self.assertEqual(a.relic_quality(group(legitimate))["error"], 1)
        for invalid in ({"a":"error", "b":"error"}, {"a":"error"}, {"a":"sampled", "b":"error"}):
            with self.assertRaises(g.BrokenRelease):
                a.relic_quality(group(invalid))

    def test_failures_remain_isolated(self):
        with patch.object(a, "JOBS", ()), patch.object(a.edge, "read_snapshot", side_effect=TimeoutError) as f, \
                patch.object(a, "os", SimpleNamespace(getenv=lambda key: None)):
            self.assertEqual(a.main(), 1)
            self.assertEqual(f.call_count, len(a.edge.SITES))

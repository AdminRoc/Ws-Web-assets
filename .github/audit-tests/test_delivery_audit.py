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

    def test_unresolved_drift_always_fails(self):
        snap = SimpleNamespace(budget=a.edge.capacity({"x": 17}, 100),
                               bodies={"x": b"1"}, retries=0, pointer={"snapshot": {"slot": "b"}})
        for age in (-1, 5, 1800, 4000):
            report = a.Report()
            a.delivery("item", snap, g.GitReceipt("new", "old", False, 1, age), report)
            self.assertTrue(report.failed)

    def test_sizing_rounds_each_file_independently(self):
        self.assertEqual(g.manifest_parts("price", raw({"files": {"a": {"bytes": 524289}},
                         "indexes": {"b": {"bytes": 2}}})), 4)


class Reconciliation(unittest.TestCase):
    def setUp(self):
        self.report = a.Report()
        self.old = SimpleNamespace(pointer={"data_revision":"42", "snapshot":{"slot":"b"}},
                                   budget=a.edge.capacity({"x":17},100), bodies={"x":b"x"}, retries=0)
        self.new = SimpleNamespace(**vars(self.old))
        self.new.pointer = {"data_revision":"43", "snapshot":{"slot":"a"}}
        self.drift = g.GitReceipt("new", "old", False, 1, 35)
        self.ok = g.GitReceipt("new", "new", True, 1, 210)
        self.states = {task.workflow:(42,False) for task in j.JOBS}
        self.now = 0
        def advance(seconds):
            self.now += seconds
        def stub(obj, key, **kwargs):
            return self.enterContext(patch.object(obj, key, **kwargs))
        stub(a.time, "monotonic", side_effect=lambda:self.now)
        self.wait = stub(a.time, "sleep", side_effect=advance)
        self.latest = stub(a,"latest",return_value=(43,"executed",False,[]))
        self.real_read = a.read_live
        self.live = stub(a,"read_live",return_value=self.new)
        self.git = stub(a,"git_receipt",return_value=self.ok)
        self.quality = stub(a,"check_quality")

    def check(self, site="relic", deadline=820):
        snap, receipt = a.reconcile(site,self.old,self.drift,self.states,{},self.report,deadline)
        a.delivery(site,snap,receipt,self.report)
        return snap

    def test_dispatch_after_scan_and_publish_only_completion(self):
        def observe(task, api, now, **kwargs):
            return 42,"executed",task.workflow=="update-data" and self.now<130,["publish-only"]
        self.latest.side_effect = observe
        self.assertIs(self.check(),self.new)
        self.assertEqual(self.now,130)
        self.assertFalse(self.report.failed)
        self.git.assert_called_once()
        self.live.assert_called_once_with("relic")
        self.quality.assert_called_once_with("relic",self.old,self.states,self.report,final=False)

    def test_new_success_never_exempts_still_different_git(self):
        self.git.return_value = self.drift
        self.check()
        self.assertTrue(self.report.failed)

    def test_no_mismatch_never_sleeps_and_no_action_list_cache_reuse(self):
        self.drift = self.ok
        self.assertIs(self.check("price"),self.old)
        self.latest.assert_not_called()
        self.wait.assert_not_called()
        api=j.Actions(100)
        api.cache={"workflows/x.yml/runs?branch=main":{}, "runs/42/attempts/1/jobs":{}}
        api.refresh_runs()
        self.assertEqual(list(api.cache),["runs/42/attempts/1/jobs"])

    def test_failed_publisher_does_not_relabel_the_original_capture(self):
        task = next(t for t in j.JOBS if t.workflow=="sync-item-kv")
        self.latest.side_effect=[(42,"executed",False,[]),g.BrokenRelease("publisher failed")]
        with patch.object(a,"JOBS",(task,)), patch.object(a.edge,"SITES",("item",)):
            self.live.return_value=self.old
            self.git.return_value=self.drift
            self.assertEqual(a.main(),1)
            self.live.assert_called_once()
            self.quality.assert_called_once()

    def test_no_dispatch_or_unrelated_producer_cannot_suppress(self):
        self.states["harvest-pinyin"] = (42,True)
        self.git.return_value = self.drift
        self.check("item")
        self.assertTrue(self.report.failed)
        self.assertEqual(self.now,20)
        self.assertEqual({c.args[0].workflow for c in self.latest.call_args_list},{"sync-item-kv"})

    def test_too_old_or_future_has_no_grace(self):
        for age in (-1,1800,7200):
            self.drift = g.GitReceipt("new","old",False,1,age)
            self.check()
            self.assertTrue(self.report.failed)
        self.wait.assert_not_called()

    def test_timeout_never_passes_as_pending(self):
        self.latest.return_value = (42,"executed",True,[])
        with self.assertRaises(g.BrokenRelease):
            self.check()
        self.assertEqual(self.now,260)
        self.live.assert_not_called()

    def test_expired_budget_and_failed_attempt_stop(self):
        with self.assertRaises(g.Unverified):
            self.check(deadline=10)
        self.latest.side_effect = g.BrokenRelease("publisher failed")
        with self.assertRaises(g.BrokenRelease):
            self.check()
        self.live.assert_not_called()

    def test_price_refreshes_run_identity_even_if_git_already_matches(self):
        self.drift = self.ok
        self.old.pointer["data_revision"]="43"
        self.assertIs(self.check("price"),self.new)
        self.assertEqual(self.states["fetch-snapshots"],(43,False))

    def test_healthy_no_delay_and_failed_new_read_never_uses_old_bytes(self):
        self.drift = self.ok
        self.assertIs(self.check(), self.old)
        self.wait.assert_not_called()
        self.live.side_effect = a.edge.PointerChanged()
        self.old.pointer["data_revision"]="44"
        with self.assertRaises(a.edge.PointerChanged):
            self.check("price")

    def test_missing_evidence_does_not_restart_a_rate_limited_read(self):
        del self.states["update-data"]
        with self.assertRaises(g.Unverified):
            self.check()
        self.latest.assert_not_called()

    def test_markup_instead_of_json_is_unknown_and_never_retried(self):
        with patch.object(a.edge, "read", return_value=b" <script>challenge</script>") as read:
            with self.assertRaisesRegex(g.Unverified, "received markup"):
                self.real_read("item")
            read.assert_called_once()

    def test_one_pointer_switch_restarts_but_a_second_is_unknown(self):
        for response, expected in [(self.old,0), (a.edge.PointerChanged(),1)]:
            with patch.object(a,"JOBS",()), patch.object(a.edge,"SITES",("item",)), \
                    patch.object(a,"read_live",side_effect=[a.edge.PointerChanged(),response]) as read:
                self.assertEqual(a.main(),expected)
                self.assertEqual(read.call_count,2)

    def test_partial_quality_failure_is_sticky(self):
        self.quality.side_effect = lambda *args, **kwargs:self.report.add("FAIL","capture","incomplete")
        self.check()
        self.assertTrue(self.report.failed)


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

    def test_partial_publication_keeps_git_evidence_but_never_turns_green(self):
        self.run["conclusion"] = self.job["conclusion"] = "failure"
        self.job["steps"].extend([dict(name="提交并推送", conclusion="success"),
                                  dict(name="Report incomplete Price capture", conclusion="failure")])
        report = a.Report()
        jobs = {"jobs":[self.job], "total_count":1}
        page = {"workflow_runs":[self.run]}
        self.api.get.side_effect = [page, jobs, jobs]
        watched = {(42,2)}
        state = j.latest(self.task, self.api, self.now, watched=watched, on_partial=report.partial)
        self.assertEqual(state, (42, "partial", False, []))
        self.assertFalse(watched)
        self.assertTrue(report.failed)
        self.assertEqual(len(report.lines), 1)
        snap = SimpleNamespace(pointer={"data_revision":"42"})
        receipt = SimpleNamespace(current=True)
        a.reconcile("price", snap, receipt, {"fetch-snapshots":(42,False)}, {}, report, 0)
        self.assertTrue(report.lines[0].startswith("FAIL fetch-snapshots"))
        with self.assertRaises(j.PartialCapture):
            self.check()
        for step in self.job["steps"][:-1]:
            step["conclusion"] = "skipped"
            self.api.get.side_effect = [page,jobs]
            with self.assertRaises(g.BrokenRelease):
                j.latest(self.task, self.api, self.now, on_partial=report.partial)
            step["conclusion"] = "success"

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

    def test_publish_only_dispatch_after_scan_uses_fresh_attempt_evidence(self):
        task = next(t for t in j.JOBS if t.workflow=="update-data")
        previous = dict(self.run,path=".github/workflows/update-data.yml")
        publisher = dict(previous,id=43,status="in_progress",conclusion=None)
        job = self.make_job(task)
        job["steps"].extend([{"name":"Restore verified prior prices after an incomplete refresh","conclusion":"skipped"},
                             {"name":"Build Price Database (B)","conclusion":"success"}])
        publishing = self.make_job(task)
        publishing["run_id"]=43
        publishing["steps"][0]["conclusion"]="skipped"
        publishing["steps"].append({"name":"Verify committed relic release manifest","conclusion":"success"})
        observed=set()
        api=j.Actions(time.monotonic()+20)
        def fixture(key):
            if "workflow_runs" in key or "/runs?" in key:
                return {"workflow_runs":[publisher,previous]}
            return {"total_count":1,"jobs":[publishing if "/43/" in key else job]}
        api.get=fixture
        self.assertEqual(j.latest(task,api,self.now,watched=observed),(42,"executed",True,[]))
        self.assertEqual(observed,{(43,2)})
        publisher.update(status="completed",conclusion="success")
        self.assertEqual(j.latest(task,api,self.now,watched=observed),(42,"executed",False,["publish-only"]))
        self.assertFalse(observed)

    def test_pending_attempt_cannot_disappear_or_be_hidden_by_newer_success(self):
        observed = {(43,1)}
        self.api.get.side_effect = [{"workflow_runs":[self.run]}]
        with self.assertRaises(g.Unverified):
            j.latest(self.task,self.api,self.now,watched=observed)
        failed = dict(self.run,id=43,run_attempt=1,conclusion="failure")
        self.api.get.side_effect = [{"workflow_runs":[dict(self.run,id=44),failed]},
                                    {"total_count":1,"jobs":[dict(self.job,run_id=43,run_attempt=1)]}]
        with self.assertRaises(g.BrokenRelease):
            j.latest(self.task,self.api,self.now,watched=observed)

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
    def fixture(self, partial=False, isolated=False):
        stamp = "2026-12-16T09:00:00Z"
        batch = dict(time=stamp, batch_id="github:42", captured_items=1, planned_items=2 if partial else 1,
                     error_items=0, items={"a": dict(avg=None, count=0, used=0, special=True, total=0)})
        if isolated:
            metric = dict(avg=12, count=1, used=1)
            batch["items"]["a"] = dict(metric, total=1, max_rank=5, rank_excluded=1,
                                      avg_max=metric, avg_zero=dict(avg=None, count=0, used=0))
        batch["sample_sha256"] = a.price.sample_digest(batch)
        day = "2026-12-16"
        current = lambda **kw: raw(dict(data_revision="42", **kw))
        snap = current(date=day, generated=stamp, batches=[batch])
        ids = {"a": "u", "b": "v"} if partial else {"a": "u"}
        catalog = {k: {} for k in ids}
        if isolated:
            catalog["a"]["maxRank"] = 5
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

    def test_rank_isolation_warns_only_after_complete_bound_sample(self):
        for partial, run_id in [(False,42), (True,42), (False,41)]:
            report = a.Report()
            a.check_quality("price", self.fixture(partial, isolated=True),
                            {"fetch-snapshots": (run_id, False)}, report)
            self.assertEqual(report.failed, partial or run_id != 42)
            self.assertEqual(any("WARN price/rank-isolation items=1 excluded_orders=1" in line
                                 for line in report.lines), not report.failed)

    def test_run_id_and_view_identity(self):
        snap = self.fixture()
        with self.assertRaises(g.BrokenRelease):
            a.price_quality(snap, 41)
        snap.bodies["table/latest.json"] = raw({"data_revision": "41"})
        with self.assertRaises(g.BrokenRelease):
            a.price_quality(snap, 42)

    def test_relic_restored_group_reports_failure_even_with_valid_prior_bytes(self):
        task = next(t for t in j.JOBS if t.workflow == "update-data")
        report = a.Report()
        with patch.object(a, "JOBS", (task,)), patch.object(a.edge, "SITES", ()), \
                patch.object(a, "latest", return_value=(42, "retained-quotes", False, [])):
            a.audit(report)
        self.assertTrue(report.failed)
        self.assertTrue(any(line.startswith("FAIL update-data run=42 retained-quotes") for line in report.lines))

    def test_relic_isolation_warning_does_not_mask_a_true_error(self):
        cats = {"mod":"other","part":"other"}
        stamp = "2027-01-01T04:00:00Z"
        for state in ("insufficient-orders", "error"):
            quotes = dict(generated=stamp, categoriesSha256=a.quotes.category_digest(cats),
                          items={"mod":dict(name="Mod",history=[dict(price=10,time=stamp)],
                                            recent_avg=10, three_day_avg=10, sample_count=1,
                                            sampledAt=stamp, sampleState="sampled")},
                          observations={"mod":dict(state="sampled", observedAt=stamp, rankExcluded=1),
                                        "part":dict(state=state, observedAt=stamp)})
            bodies = {"prices.json":raw(quotes), "prices-summary.json":raw(a.quotes.summarize_quotes(quotes)),
                      "item-categories.json":raw(cats), "reward-items.json":raw([dict(urlName=k) for k in cats])}
            report = a.Report()
            a.check_quality("relic", SimpleNamespace(bodies=bodies), {}, report)
            self.assertEqual(report.failed, state == "error")
            self.assertIn("WARN relic/rank-isolation items=1 excluded_orders=1", report.lines)
            quotes["observations"]["mod"]["rankExcluded"] = True
            bodies.update({"prices.json":raw(quotes), "prices-summary.json":raw(a.quotes.summarize_quotes(quotes))})
            with self.assertRaises(RuntimeError):
                a.relic_quality(bodies)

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


class TransportHealth(unittest.TestCase):
    def test_markers_use_original_automatic_attempts_only(self):
        api = Mock()
        api.get.side_effect = [
            {"workflow_runs": [dict(id=i, status="completed", conclusion="success")
                               for i in (105, 104, 103, 102, 101)]}
        ] + [
            {"jobs": [{"steps": [{"name": a.MARKER, "conclusion": status}]}]}
            for status in ("skipped", "success")]
        self.assertEqual(a.recent_incidents(api, 104), [102])
        keys = [c.args[0] for c in api.get.call_args_list]
        self.assertIn("event=workflow_run", keys[0])
        self.assertTrue(keys[1].endswith("/103/attempts/1/jobs"))
        self.assertTrue(keys[2].endswith("/102/attempts/1/jobs"))

    def test_recovered_read_and_repeated_failures(self):
        for events, previous, expected in [([], [], False), (["price"], [], False),
                (["price", "relic"], [], True), (["price"], [102], True),
                (["price"], a.Unverified("history unavailable"), True)]:
            report = a.Report()
            with tempfile.TemporaryDirectory() as root:
                output = Path(root) / "output"
                with patch.dict(a.os.environ, GITHUB_ACTIONS="true", GITHUB_OUTPUT=str(output),
                                GITHUB_RUN_ID="104"), patch.object(a, "recent_incidents",
                                side_effect=[previous]) as history:
                    a.network_health(report, events)
                    self.assertEqual(report.failed, expected)
                    self.assertEqual(history.called, bool(events))
                    if events:
                        self.assertEqual(output.read_text().strip(), "incident=true")

    def test_failed_legacy_audit_or_broken_marker_cannot_attest_to_clean_reads(self):
        for name in (a.MARKER, "Compare production steps, Git trees, capacity and live snapshots"):
            api = Mock()
            api.get.side_effect = [
                {"workflow_runs": [dict(id=15, status="completed", conclusion="failure")]},
                {"jobs": [{"steps": [{"name": name, "conclusion": "failure"}]}]}]
            with self.assertRaises(a.Unverified):
                a.recent_incidents(api, 16)

    def test_only_safe_diagnostics_are_kept(self):
        events = []
        token = a._incidents.set(events)
        try:
            def probe(site, full, fetch):
                return fetch("private", "start=10 count=3", 30)
            error = a.HTTPError("private", 503, "secret", {"X-WFS-Stage":"chunk-read",
                "X-WFS-Failed-Part":"11", "X-WFS-Read-Ms":"15000"}, None)
            with patch.object(a.edge, "read_snapshot", probe), patch.object(a.edge, "read", side_effect=error):
                with self.assertRaises(a.HTTPError):
                    a.read_live("price")
            self.assertEqual(events, ["price/start=10 count=3/503/chunk-read part=11 kv_ms=15000"])
        finally:
            a._incidents.reset(token)


class KVRecovery(unittest.TestCase):
    def simulate(self, case):
        parts = [b"{}", b"1", b"2", b"3"]
        names = ["item-release.json", "x", "y", "z"]
        files = {name: dict(start=i, count=1, sha256=hashlib.sha256(parts[i]).hexdigest())
                 for i, name in enumerate(names)}
        ptr = dict(schema_version=1, generation="1", assets_revision="a"*40,
                   source_repository="Ws-Web", assets_release_path="data/item/item-release.json",
                   snapshot=dict(slot="b", files=files))
        calls, events = {}, []

        def read(url, label, timeout):
            if label == "pointer":
                if calls and case == "switch":
                    ptr["generation"] = "2"
                return raw(ptr)
            i = int(label.split()[0].split("=")[1])
            urls = calls.setdefault(i, [])
            urls.append(url)
            self.assertEqual(len(set(urls)), 1)
            if (len(urls)==1 and (i<3 or case=="fourth")) or (i==2 and case=="persistent"):
                h = {"X-WFS-Stage":"chunk-read", "X-WFS-Failed-Part":str(i), "X-WFS-Read-Ms":"15001"}
                if i == 2 and case == "backoff":
                    h["Retry-After"] = "30"
                raise a.HTTPError(url, 503, "", h, None)
            return b"bad" if i == 2 and case == "corrupt" else parts[i]

        token = a._incidents.set(events)
        try:
            with patch.object(a.edge, "read", read), patch.object(time, "sleep"), \
                    patch.object(a.edge, "inventory", return_value=dict(zip(names,map(len,parts)))):
                result = a.read_live("item")
        finally:
            a._incidents.reset(token)
            self.assertTrue(all(len(v)<=2 for v in calls.values()))
        self.assertEqual(len(events), 3)
        self.assertEqual(result.retries, 3)
        self.assertEqual(result.bodies, dict(zip(names,parts)))

    def test_no_retry_when_slow_read_cannot_fit(self):
        clock = [0]
        def snapshot(site, full, fetch):
            with self.assertRaises(a.HTTPError):
                fetch("same", "start=1 count=1", 30)
            clock[0] = 80
            fetch("same", "start=1 count=1", 30)
        headers = {"X-WFS-Stage":"chunk-read", "X-WFS-Failed-Part":"1", "X-WFS-Read-Ms":"15000"}
        with patch.object(a.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(a.edge, "read_snapshot", snapshot), \
             patch.object(a.edge, "read", side_effect=a.HTTPError("same",503,"",headers,None)) as read:
            with self.assertRaises(a.Unverified):
                a.read_live("item")
            self.assertEqual(read.call_count, 1)

    def test_three_slow_ranges(self):
        self.simulate("recover")
        for case, error in [("persistent",a.HTTPError), ("backoff",a.HTTPError),
                            ("corrupt",ValueError), ("switch",a.edge.PointerChanged),
                            ("fourth",a.HTTPError)]:
            with self.subTest(case=case), self.assertRaises(error):
                self.simulate(case)


class PipelineEvidence(unittest.TestCase):
    def test_capacity_and_clocks(self):
        for percent, threshold in [(74,0),(75,75),(84,75),(85,85),(94,85),(95,95)]:
            budget = SimpleNamespace(parts=1, largest=1, pointer_bytes=(percent*a.edge.MAX_POINTER+99)//100)
            self.assertEqual(a.capacity_level(budget), threshold)
        now = datetime(2026,12,25,13,tzinfo=timezone.utc)
        self.assertEqual(a.describe_age("2026-12-25T09:32:48Z", now), "207m")
        self.assertEqual(a.describe_age("2026-12-25T14:00:00Z", now), "future")
        self.assertEqual(a.describe_age(None, now), "unknown")

    def test_independent_catalogs_and_reused_slugs(self):
        item = SimpleNamespace(bodies={"wm-items.json":raw({"items":[{"slug":"a","id":"stable"}]})})
        for ids, level in [({"a":"stable"},"OK"),({"b":"stable"},"WARN"),({"a":"different"},"FAIL")]:
            report = a.Report()
            price = SimpleNamespace(bodies={"meta/wm-identities.json":raw({"items":ids}),
                "meta/items.json":raw({"items":{k:{} for k in ids}})})
            a.compare_identities(item, price, report)
            self.assertTrue(report.lines[-1].startswith(level))

    def test_limits_follow_identity_even_after_rename(self):
        item = SimpleNamespace(bodies={"wm-items.json":raw({"items":[dict(slug="a",id="stable",maxRank=5)]})})
        price = SimpleNamespace(bodies={"meta/wm-identities.json":raw({"items":{"b":"stable"}}),
            "meta/items.json":raw({"items":{"b":{"maxRank":7}}})})
        report = a.Report()
        a.compare_identities(item, price, report)
        self.assertIn("different_limits=1",report.lines[0])
        self.assertFalse(report.failed)

    def test_partial_is_failure_even_after_delivery(self):
        task = next(task for task in j.JOBS if task.workflow == "fetch-snapshots")
        run = dict(id=42, run_attempt=1, conclusion="failure")
        steps = [dict(name=name,conclusion="success") for name in
                 ["提交并推送","Verify Price capture coverage","Verify and publish price raw release pointer"]]
        steps.append(dict(name="Report incomplete Price capture", conclusion="failure"))
        with self.assertRaisesRegex(g.BrokenRelease,"partial capture"):
            j.attempt_result(task,run,[dict(name="fetch",run_id=42,run_attempt=1,steps=steps)])

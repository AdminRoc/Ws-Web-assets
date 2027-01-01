"""No live requests, real scheduling, credentials, workflow dispatches or issue writes."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import dispatch_watch as w

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def run(target, age=60, **attrs):
    row = dict(id=10, path=".github/workflows/" + target, event="workflow_dispatch",
               head_branch="main", run_attempt=1, status="completed", conclusion="success",
               actor={"login": "AdminRoc"}, display_title="producer [cf-scheduler]",
               created_at=(NOW-timedelta(minutes=age)).isoformat(), head_sha="e"*40)
    return dict(row, **attrs)


def page(*rows):
    return dict(total_count=len(rows), workflow_runs=list(rows))


def history(age=60, **overrides):
    previous = run(w.SELF, age, id=90, event="schedule", display_title="watch")
    previous.update(overrides)
    return page(run(w.SELF, 0, id=100, event="schedule"), previous)


def jobs(marker="gap", **attrs):
    job = dict(run_id=90, run_attempt=1, name="watch", steps=[
        dict(name=w.MARKERS[marker], conclusion="success", completed_at=(NOW-timedelta(hours=1)).isoformat())])
    return dict(total_count=1, jobs=[dict(job, **attrs)])


class Signals(TestCase):
    def decide(self, a, b, *extra, event="schedule", attempt=1):
        self.read = Mock(side_effect=[a, b, *extra])
        return w.assess(self.read, NOW, event, 100, attempt)

    def test_healthy_two_gets_and_no_lookback(self):
        result = self.decide(page(run(w.BUILD)), page(run(w.PRICE)))
        self.assertEqual(result, ("ok", False))
        self.assertEqual(self.read.call_count, 2)
        for args, _ in self.read.call_args_list:
            self.assertIn("branch=main", args[0])
            self.assertIn("event=workflow_dispatch", args[0])

    def test_failure_still_proves_dispatch_and_one_silent_target_is_not_total_loss(self):
        for status in ("queued", "in_progress", "completed"):
            result = self.decide(page(run(w.BUILD, status=status, conclusion="failure")), page())
            self.assertEqual(result, ("partial", False))

    def test_two_scheduled_negative_observations_required(self):
        self.assertEqual(self.decide(page(), page(), page()), ("gap", False))
        self.assertEqual(self.decide(page(), page(), history(), jobs()), ("gap", True))
        self.assertEqual(self.decide(page(), page(), history(), jobs("unknown")), ("gap", False))
        self.assertEqual(self.decide(page(), page(), history(), jobs("healthy")), ("gap", False))

    def test_manual_checks_and_reruns_cannot_issue_an_alert(self):
        for mode, attempt in [("workflow_dispatch", 1), ("schedule", 2)]:
            self.assertEqual(self.decide(page(), page(), event=mode, attempt=attempt), ("gap", False))
            self.assertEqual(self.read.call_count, 2)

    def test_old_rerun_or_manual_or_publish_only_cannot_reset_clock(self):
        for attrs in [dict(run_attempt=3, updated_at=NOW.isoformat(), age=800),
                      dict(display_title="manual"), dict(display_title="p [publish-only]")]:
            self.assertEqual(self.decide(page(), page(run(w.PRICE, **attrs)), history(), jobs()), ("gap", True))

    def test_sparse_pair_requires_uninterrupted_silence(self):
        step = dict(name=w.MARKERS["gap"], conclusion="success",
                    completed_at=(NOW-timedelta(minutes=499)).isoformat())
        self.assertEqual(self.decide(page(), page(), history(500), jobs(steps=[step])), ("gap", True))
        self.assertEqual(self.read.call_count, 4)
        for target in (w.BUILD, w.PRICE):
            pages = [page(run(f, 370)) if f == target else page() for f in (w.BUILD, w.PRICE)]
            self.assertEqual(self.decide(*pages, history(500), jobs(steps=[step])), ("gap", False))

    def test_stale_or_bunched_observations_never_confirm(self):
        for prev in (history(15), history(721), history(run_attempt=2), history(status="in_progress")):
            self.assertEqual(self.decide(page(), page(), prev), ("gap", False))
        fresh = [dict(name=w.MARKERS["gap"], conclusion="success",
                      completed_at=(NOW-timedelta(minutes=5)).isoformat())]
        self.assertEqual(self.decide(page(), page(), history(), jobs(steps=fresh)), ("gap", False))

    def test_incomplete_api_or_unexpected_identity_is_not_outage(self):
        for p in [dict(total_count=1, workflow_runs=[]), {}, page(run(w.PRICE)),
                  page(run(w.BUILD, head_branch="other")), page(run(w.BUILD, created_at="bad")),
                  page(run(w.BUILD, age=-10)), page(run(w.BUILD, actor={"login":"other"})),
                  page(run(w.BUILD, event="workflow_run")), page(run(w.BUILD),run(w.BUILD)),
                  page(run(w.BUILD, run_attempt=False)), page(run(w.BUILD, id=0))]:
            with self.subTest(p=p):
                self.assertEqual(self.decide(p, page(), history(), jobs()), ("unknown", False))

    def test_ambiguous_or_truncated_previous_jobs_do_not_confirm(self):
        for prior in (jobs(run_attempt=2), jobs(run_id=999), jobs(steps=[]), {"jobs": [], "total_count": 1}):
            self.assertNotEqual(self.decide(page(), page(), history(), prior), ("gap", True))

    def test_stale_dispatch_but_still_running_is_separate(self):
        self.assertEqual(self.decide(page(run(w.BUILD, 390, status="in_progress")), page(),
                                     history(), jobs()), ("busy", False))

    def test_boundary_and_recovery(self):
        self.assertEqual(self.decide(page(run(w.BUILD, 359)), page()), ("partial", False))
        self.assertEqual(self.decide(page(run(w.BUILD, 360)), page(), history(), jobs()), ("gap", True))
        self.assertEqual(self.decide(page(), page(run(w.PRICE, 0))), ("partial", False))

    def test_quota_stops_remaining_reads(self):
        for kind in ("primary-rate-limit", "secondary-rate-limit"):
            read = Mock(side_effect=RuntimeError(kind))
            self.assertEqual(w.assess(read, NOW, "schedule", 100, 1), ("unavailable", False))
            self.assertEqual(read.call_count, 1)

    def test_no_write_or_collection_capability(self):
        flow = (ROOT/".github/workflows"/w.SELF).read_text(encoding="utf-8")
        self.assertIn("schedule:", flow)
        for bad in ("write", "KV_WRITE_TOKEN", "PRIVATE_REPO_PAT", "workflow_run:", "dispatches",
                    "git push", "ws-web-batch-lock", "check_edge.py"):
            self.assertNotIn(bad, flow)
        for marker in w.MARKERS.values():
            self.assertEqual(flow.count("name: " + marker + "\n"), 1)
        with patch.object(w, "json_once", return_value=page()) as get:
            self.assertEqual(w.reader("fixture")("Ws-Web-assets/actions/workflows/build-wm-data.yml/runs"), page())
            self.assertEqual(get.call_args.args[0].get_method(), "GET")


    def test_bootstrap_evidence_is_exact_and_expires(self):
        rid, sha, created = w.PRE_TAG[w.BUILD]
        origin = w.moment(created)
        example = run(w.BUILD, id=rid, created_at=created, head_sha=sha, display_title="legacy")
        self.assertTrue(w.signal(page(example), w.BUILD, origin)[0])
        self.assertFalse(w.signal(page(example), w.BUILD, origin+w.SILENCE)[0])
        for changed in [dict(head_sha="a"*40), dict(id=rid+1), dict(created_at=origin.isoformat())]:
            self.assertFalse(w.signal(page(dict(example, **changed)), w.BUILD, origin)[0])

    def test_two_bad_reads_are_not_a_dispatch_outage(self):
        self.assertEqual(self.decide({}, history(), jobs("unknown")), ("unknown", True))
        self.assertEqual(self.decide(RuntimeError("permission"), history(), jobs("unknown")), ("unknown", True))

    def test_api_failure_while_confirming_does_not_fabricate_a_second_vote(self):
        for problem in ("timeout", "network", "server-error", "primary-rate-limit"):
            self.assertEqual(self.decide(page(), page(), history(), RuntimeError(problem)), ("unavailable", False))

    def test_busy_when_old_and_active_for_both_observations(self):
        for state in w.ACTIVE:
            self.assertEqual(self.decide(page(run(w.BUILD, 450, status=state)), page(), history(), jobs("busy")),
                             ("busy", True))

    def test_earlier_or_replayed_schedule_cannot_vote(self):
        for prev in (page(run(w.SELF, 0, event="schedule", id=101), *history()["workflow_runs"]),
                     history(event="workflow_dispatch"), history(conclusion="cancelled")):
            self.assertFalse(self.decide(page(), page(), prev)[1])

    def test_duplicate_or_contradictory_votes(self):
        steps = jobs()["jobs"][0]["steps"] + jobs("healthy")["jobs"][0]["steps"]
        self.assertEqual(self.decide(page(), page(), history(), jobs(steps=steps)), ("gap", False))

    def test_later_manual_run_does_not_hide_an_automatic_receipt(self):
        rows = page(run(w.PRICE, 50), run(w.PRICE, 15, id=11, display_title="capture [manual]"))
        self.assertEqual(self.decide(page(run(w.BUILD)), rows), ("ok", False))

"""Read only main-branch attempts. A successful wrapper is not a producer receipt."""
import json
import os
import subprocess
from dataclasses import dataclass
from datetime import datetime
from urllib.request import Request

from delivery_git import REPOS, Unverified, BrokenRelease
from github_read import bounded_read, json_once, within

# Each tuple names a required step and any former name used during a rollout.
PUBLISH = "Stage verified KV snapshot and publish current pointer"
RELIC_PUBLISH = "Verify and publish relic raw release pointer"


@dataclass(frozen=True)
class Job:
    site: str
    workflow: str
    name: str
    steps: tuple
    max_hours: int = 8


JOBS = (
    Job("item", "build-wm-data", "build", (
        ("Read official drop input once",),
        ("Build and commit the Assets catalog release", "Build and publish only the contracted item sources to Ws-Web"))),
    Job("item", "harvest-wm-items-i18n", "harvest", (
        ("Build and commit the Assets translation release", "Build and publish only the contracted translation source to Ws-Web"),)),
    Job("item", "sync-item-kv", "publish", ((PUBLISH,),)),
    Job("price", "fetch-snapshots", "fetch", (
        ("抓取全量快照",), ("Verify Price capture coverage",), ("Verify and publish price raw release pointer",))),
    Job("relic", "update-data", "update-data", (
        ("Build Relic Database (A)",), ("Validate the complete quote group",), (RELIC_PUBLISH,))),
    Job("relic", "monitor-relic-dates", "monitor", (
        ("Rebuild relic deep-date DB (wiki module + version maps + patchlogs)",),
        ("Verify complete lifecycle coverage and canonical rewards",), (RELIC_PUBLISH,)), 26),
    Job("item", "harvest-icons", "harvest", (
        ("Verify the icon catalog without harvesting or publishing",),), 50),
    Job("item", "harvest-wiki-icons", "harvest", (
        ("Verify the icon catalog without harvesting or publishing",),), 192),
    Job("item", "harvest-auction-dicts", "harvest", (
        ("Generate and commit the Assets auctions release", "Run harvest script"),), 192),
    Job("item", "harvest-pinyin", "harvest", (
        ("Generate and commit the Assets pinyin release", "生成拼音表"),), 192),
    Job("item", "publish-runtime-data", "publish", (
        ("Build shared translations and Chinese SolNode names",),
        ("Verify the published EELog descriptor and pinned artifact bytes",)), 50),
)


class Actions:
    """The CI token goes to api.github.com only. Locally gh uses its own account."""
    def __init__(self, deadline):
        self.deadline = deadline
        self.remaining = 36
        self.cache = {}

    def refresh_runs(self):
        # Completed job evidence belongs to an immutable attempt. Run lists
        # are mutable and can change between the scan and the Git comparison.
        self.cache = {key: value for key, value in self.cache.items() if "/attempts/" in key}

    def get(self, key):
        if key in self.cache:
            return self.cache[key]
        if self.remaining <= 0:
            raise Unverified("Actions read budget exhausted")
        self.remaining -= 1
        if os.getenv("GITHUB_ACTIONS") == "true":
            req = Request("https://api.github.com/" + key, headers={
                "Authorization": "Bearer " + os.environ["GH_TOKEN"],
                "Accept": "application/vnd.github+json", "User-Agent": "wfspeed-delivery-audit"})
            try:
                value = bounded_read(lambda seconds: json_once(req, seconds), "workflow evidence",
                                     self.deadline, delays=(3,))
            except RuntimeError as exc:
                # A quota response applies across the shared token. A missing job or
                # repository-specific permission failure must not mask the other sites.
                kind = next((v for v in ("primary-rate-limit", "secondary-rate-limit", "permission",
                                         "unavailable", "timeout", "network", "server-error", "time-budget")
                             if v in str(exc)), "unavailable")
                if kind.endswith("-rate-limit") or kind == "time-budget":
                    self.remaining = 0
                raise Unverified("Actions " + kind) from None
        else:
            value = json.loads(subprocess.check_output(["gh", "api", key],
                               stderr=subprocess.DEVNULL, timeout=within(self.deadline, 25)))
        self.cache[key] = value
        return value


def step_state(steps, names):
    matches = [s["conclusion"] for s in steps if s["name"] in names]
    if len(matches) != 1:
        raise Unverified("producer step missing or duplicated")
    return matches[0]


class PartialCapture(BrokenRelease):
    """Price published a real batch, but its coverage check reported gaps."""


def attempt_result(task, run, jobs):
    selected = [j for j in jobs if j["name"] == task.name]
    if len(selected) != 1:
        raise Unverified("missing or duplicate producer job")
    job = selected[0]
    if job.get("run_id") != run["id"] or job.get("run_attempt") != run["run_attempt"]:
        raise Unverified("job attempt mismatch")
    if run["conclusion"] != "success":
        if task.workflow == "fetch-snapshots":
            steps = job.get("steps") or []
            ok = {s.get("name") for s in steps if s.get("conclusion") == "success"}
            bad = [s.get("name") for s in steps if s.get("conclusion") == "failure"]
            if (bad == ["Report incomplete Price capture"] and
                    {"提交并推送", "Verify Price capture coverage",
                     "Verify and publish price raw release pointer"} <= ok):
                raise PartialCapture(f"Price run {run['id']} partial capture; publication verified; do not replay")
        raise BrokenRelease("most recent completed workflow failed")
    if job["conclusion"] == "skipped":
        return "guard"
    if job["conclusion"] != "success":
        raise BrokenRelease("producer did not complete")
    steps = job["steps"]
    if task.site in ("price", "relic") and task.name != "monitor":
        verify = "Verify committed " + ("relic " if task.site == "relic" else "") + "release manifest"
        if step_state(steps, task.steps[0]) == "skipped" and step_state(steps, (verify,)) == "success":
            if step_state(steps, task.steps[-1]) == "success":
                return "publish-only"
    if any(step_state(steps, names) != "success" for names in task.steps):
        raise BrokenRelease("required production or publication step did not succeed")
    if task.workflow == "update-data":
        if step_state(steps, ("Restore verified prior prices after an incomplete refresh",)) == "success":
            return "retained-quotes"
        if step_state(steps, ("Build Price Database (B)",)) != "success":
            raise BrokenRelease("missing Relic quote outcome")
    return "executed"


def latest(task, api, now, *, watched=None, on_partial=None):
    def classify(run, jobs):
        try:
            return attempt_result(task, run, jobs)
        except PartialCapture as error:
            # Only the audit can retain a failed attempt for Git reconciliation.
            # Without a failure sink, or without complete evidence, fail closed.
            if on_partial is None:
                raise
            on_partial(task.workflow, error)
            job = next(j for j in jobs if j["name"] == task.name)
            steps = job["steps"]
            if (run["conclusion"] != "failure" or job.get("conclusion") != "failure"
                    or step_state(steps, ("Report incomplete Price capture",)) != "failure"
                    or any(step_state(steps, names) != "success" for names in (*task.steps, ("提交并推送",)))):
                raise
            return "partial"

    prefix = "repos/AdminRoc/" + REPOS[task.site] + "/actions/"
    page = api.get(prefix + "workflows/" + task.workflow + ".yml/runs?branch=main&per_page=8&exclude_pull_requests=true")
    if watched is not None:
        # Keep tracking the exact attempts observed in flight, even if a
        # newer success has moved them below the latest producer.
        attempts = {(r["id"], r["run_attempt"]): r for r in page["workflow_runs"]}
        for key in list(watched):
            run = attempts.get(key)
            if not run or run["head_branch"] != "main" or run["path"] != ".github/workflows/" + task.workflow + ".yml":
                raise Unverified("observed publisher attempt no longer verifiable")
            if run["status"] != "completed":
                continue
            rid, attempt = key
            result = api.get(prefix + f"runs/{rid}/attempts/{attempt}/jobs?per_page=100")
            if len(result["jobs"]) != result["total_count"]:
                raise Unverified("incomplete publisher evidence")
            classify(run, result["jobs"])
            watched.remove(key)
    pending = False
    skipped = []
    for run in page["workflow_runs"]:
        if run["head_branch"] != "main" or run["path"] != ".github/workflows/" + task.workflow + ".yml":
            raise Unverified("unexpected workflow or branch")
        if task.workflow == "publish-runtime-data" and "[translations]" not in run["display_title"]:
            continue
        rid, attempt = run["id"], run["run_attempt"]
        if any(type(k) is not int or k < 1 for k in (rid, attempt)):
            raise Unverified("invalid run or attempt")
        created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        age = (now - created).total_seconds()
        if age < -300:
            raise Unverified("future run time")
        if run["status"] != "completed":
            if age > 2 * 3600:
                raise BrokenRelease("workflow still incomplete after two hours")
            if watched is not None:
                watched.add((rid, attempt))
            pending = True
            continue
        print(f"  {task.workflow} run={rid} attempt={attempt} age_h={age/3600:.2f}")
        result = api.get(prefix + f"runs/{rid}/attempts/{attempt}/jobs?per_page=100")
        if len(result["jobs"]) != result["total_count"]:
            raise Unverified("incomplete job history")
        status = classify(run, result["jobs"])
        if status in ("guard", "publish-only"):
            skipped.append(status)
            continue
        # A retry can finish hours after creation. Use the actual production step,
        # never a later notification or a publish-only completion.
        job = next(k for k in result["jobs"] if k["name"] == task.name)
        producer = next(k for k in job["steps"] if k["name"] in task.steps[0])
        completed = datetime.fromisoformat(producer["completed_at"].replace("Z", "+00:00"))
        if completed < created or (completed - now).total_seconds() > 300:
            raise Unverified("inconsistent producer time")
        if (now - completed).total_seconds() > task.max_hours * 3600:
            raise BrokenRelease("no recent successful producer")
        print(f"  {task.workflow} producer_step_completed={completed.isoformat()}")
        return rid, status, pending, skipped
    raise Unverified("no producer receipt in the bounded window")

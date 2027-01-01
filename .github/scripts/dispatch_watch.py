"""Low-cost independent liveness check. No production calls or writable state.

A submitted workflow is a dispatch receipt, not proof of successful capture or
of the identity of a Cloudflare instance. Production quality is checked separately.
"""
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from urllib.request import Request

from github_read import bounded_read, json_once, monotonic_deadline

ASSETS = "Ws-Web-assets"
BUILD, PRICE = "build-wm-data.yml", "fetch-snapshots.yml"
SELF = "watch-scheduler.yml"
SOURCES = ((ASSETS, BUILD), ("Ws-Web-price-data", PRICE))
SILENCE = timedelta(hours=6)
MARKERS = {"gap": "Record missing receipts", "busy": "Record long-running work",
           "unknown": "Record incomplete evidence", "healthy": "Record recent receipt"}
ACTIVE = {"queued", "waiting", "in_progress", "requested", "pending"}
# Before display titles were tagged, these exact main runs logged
# CF_SCHEDULE_FALLBACK=true. They expire under the same six-hour rule.
PRE_TAG = {
    BUILD: (49805474870, "7d829f4e82df48ee6f75b89cd779115fc30745a4", "2026-12-16T13:16:03Z"),
    PRICE: (49778414500, "af0e3d546251bebeb163bf0454c6f20a79d39333", "2026-12-16T10:46:03Z"),
}


def reader(token):
    deadline = monotonic_deadline(60)

    def get(path):
        req = Request("https://api.github.com/repos/AdminRoc/" + path, headers={
            "Authorization": "Bearer " + token, "User-Agent": "WFSpeed-dispatch-watch",
            "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
        return bounded_read(lambda seconds: json_once(req, seconds), "dispatch history",
                            deadline, timeout=10, delays=(3,))
    return get


def moment(stamp):
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if not parsed.tzinfo:
        raise ValueError("timestamp")
    return parsed


def listing(repo, file, event, now):
    # Bounded event window so an old quarantined Price queue entry never becomes a pulse.
    cutoff = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"{repo}/actions/workflows/{file}/runs?" + urlencode(dict(
        branch="main", event=event, created=">=" + cutoff, per_page=50, exclude_pull_requests="true"))


def checked_rows(page, file, event, now):
    rows, n = page["workflow_runs"], page["total_count"]
    if not isinstance(rows, list) or type(n) is not int or n != len(rows):
        raise ValueError("history incomplete")
    ids = set()
    for row in rows:
        if (row["path"] != ".github/workflows/" + file or row["event"] != event
                or row["head_branch"] != "main" or row["id"] in ids
                or any(type(row[k]) is not int or row[k] < 1 for k in ("id", "run_attempt"))
                or row["status"] not in ACTIVE | {"completed"}
                or not re.fullmatch("[a-f0-9]{40}", row["head_sha"])
                or moment(row["created_at"]) > now + timedelta(minutes=2)):
            raise ValueError("inconsistent evidence")
        ids.add(row["id"])
    return sorted(rows, key=lambda r: (moment(r["created_at"]), r["id"]), reverse=True)


def signal(page, file, now):
    busy, latest = False, None
    for row in checked_rows(page, file, "workflow_dispatch", now):
        busy |= row["status"] in ACTIVE
        tagged = row["display_title"].endswith(" [cf-scheduler]")
        if not tagged and (row["id"], row["head_sha"], row["created_at"]) != PRE_TAG[file]:
            continue
        if row["actor"]["login"] != "AdminRoc":
            raise ValueError("dispatch account changed")
        # A rerun inherits its original created_at; never count updated_at or run_started_at.
        if not latest:
            latest = row
    if latest:
        age = now - moment(latest["created_at"])
        print(f"{file} run={latest['id']} created={moment(latest['created_at']).isoformat()} "
              f"attempt={latest['run_attempt']} age_min={int(age.total_seconds()/60)}")
        return age < SILENCE, busy
    print(f"{file} no marked dispatch within 24 hours")
    return False, busy


def separated(now, stamp):
    return timedelta(minutes=30) <= now - moment(stamp) <= timedelta(hours=3)


def previous_vote(get, now, current, state, sources):
    page = get(listing(ASSETS, SELF, "schedule", now))
    rows = checked_rows(page, SELF, "schedule", now)
    if not rows or rows[0]["id"] != current or len(rows) < 2:
        return False
    prior = rows[1]
    if (prior["run_attempt"] != 1 or prior["status"] != "completed"
            or prior["conclusion"] not in ("success", "failure")):
        return False
    created = moment(prior["created_at"])
    extended = not separated(now, prior["created_at"])
    if extended:
        # A sparse pair can prove continuous silence only with complete histories.
        if state != "gap" or not timedelta(hours=3) < now-created <= timedelta(hours=12):
            return False
        if any(moment(row["created_at"]) >= created for page in sources
               for row in page["workflow_runs"]):
            return False
    rid = prior["id"]
    page = get(f"{ASSETS}/actions/runs/{rid}/attempts/1/jobs?per_page=100")
    if type(page["total_count"]) is not int or page["total_count"] != len(page["jobs"]):
        raise ValueError("incomplete job evidence")
    jobs = [j for j in page["jobs"] if j["name"] == "watch"]
    if len(jobs) != 1 or jobs[0]["run_id"] != rid or jobs[0]["run_attempt"] != 1:
        return False
    votes = [step for step in jobs[0]["steps"]
             if step["name"] in MARKERS.values() and step["conclusion"] == "success"]
    return (len(votes) == 1 and votes[0]["name"] == MARKERS[state]
            and created <= moment(votes[0]["completed_at"]) <= now-timedelta(minutes=30)
            and (not extended or moment(votes[0]["completed_at"]) <= created + timedelta(minutes=30))
            and (extended or separated(now, votes[0]["completed_at"])))


def assess(get, now, event, current, attempt):
    try:
        sources, signals = [], []
        for repo, file in SOURCES:
            page = get(listing(repo, file, "workflow_dispatch", now))
            signals.append(signal(page, file, now))
            sources.append(page)
        recent = sum(fresh for fresh, _ in signals)
        if recent:
            return ("ok" if recent == len(SOURCES) else "partial"), False
        state = "busy" if any(active for _, active in signals) else "gap"
    except (ValueError, KeyError, TypeError, AttributeError, RuntimeError) as exc:
        print("Invalid or unavailable dispatch evidence:", type(exc).__name__)
        state = "unknown"
        if isinstance(exc, RuntimeError) and any(k in str(exc) for k in ("rate-limit", "time-budget")):
            return "unavailable", False
    if event != "schedule" or attempt != 1:
        return state, False
    try:
        return state, previous_vote(get, now, current, state, sources)
    except (ValueError, KeyError, TypeError, AttributeError, RuntimeError) as exc:
        print("Could not confirm consecutive observations:", type(exc).__name__)
        return "unavailable", False


def main():
    now = datetime.now(timezone.utc)
    state, confirmed = assess(reader(os.environ["GH_TOKEN"]), now, os.environ["GITHUB_EVENT_NAME"],
                              int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"]))
    detail = {
        "ok": "两条线均在六小时内收到调度标记。",
        "partial": "只有一条线收到近期调度标记，另查单仓运行质量。",
        "busy": "两条线六小时未见新派发，存在排队或执行中的任务。先查串行队列。",
        "gap": "两条线六小时均未见新派发。请核对 Worker 自然 tick、队列与 GitHub 回执。",
        "unknown": "GitHub 证据不足，无法判断派发状态。",
        "unavailable": "独立监督无法完成取证或复核。请核实 GitHub 访问与配额，不能据此判定停派。",
    }[state]
    line = f"{now.isoformat(timespec='seconds')} result={state} confirmed={confirmed} {detail}"
    print(("" if state == "ok" else "::warning::") + line)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print("### 独立派发监督\n\n" + line + "\n\n仅检查派发信号，不触发采集或发布。", file=out)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print(f"state={state}\nconfirmed={str(confirmed).lower()}", file=out)


if __name__ == "__main__":
    main()

"""Independent, read-only reconciliation. No dispatch, producer execution, checkout writes or KV token."""
import json
from contextvars import ContextVar
from http.client import IncompleteRead
from urllib.error import HTTPError
import os
import re
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import build_price_db as quotes
import capture_quality as price
import check_edge as edge
from delivery_git import BrokenRelease, Unverified, git_receipt
from delivery_jobs import Actions, JOBS, latest


def require(condition, label):
    if not condition:
        raise BrokenRelease(label)


def decode(raw):
    return json.loads(raw, object_pairs_hook=edge.unique_object)


def price_quality(snapshot, run_id, report=None):
    bodies = snapshot.bodies
    revision = snapshot.pointer["data_revision"]
    require(re.fullmatch("[1-9][0-9]*", revision), "Price revision")
    doc = decode(bodies["release-manifest.json"])
    day = doc["today"]
    # Only these fixed names reach disk, never arbitrary release paths.
    require(re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}", day), "Price date")
    selected = ["meta/latest.json", "meta/items.json", "meta/wm-identities.json",
                "meta/item-averages.json", "snapshots/" + day + ".json"]
    for key in selected + ["table/latest.json", "release/daily-index.json",
                           "release/series-index.json", "release/snapshots-index.json"]:
        if key == "meta/wm-identities.json":
            continue  # Stable identity sidecar. inspect_capture checks live IDs instead.
        require(decode(bodies[key]).get("data_revision") == revision, "Price mixed data revisions")
    require(decode(bodies["meta/latest.json"])["today"] == day and
            decode(bodies["table/latest.json"])["day"] == day, "Price mixed sampling days")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for key in selected:
            path = root / key
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(bodies[key])
        coverage = price.inspect_capture(root, revision)
    counts = (f"sampled={coverage.successful}/{coverage.planned} missing={coverage.missing} "
              f"errors={coverage.errors} revision={revision}")
    require(coverage.complete, "Price partial capture " + counts)
    if run_id is not None:
        require(str(run_id) == revision, "Price committed sample differs from the producer attempt")
    if report is not None and coverage.isolated_items:
        report.add("WARN", "price/rank-isolation",
                   f"items={coverage.isolated_items} excluded_orders={coverage.excluded_orders} revision={revision}")
    return counts


def relic_quality(bodies):
    prices, summary, categories = [decode(bodies[k]) for k in quotes.QUOTE_FILES]
    quotes.validate_quotes(prices, summary, categories)
    end = datetime.fromisoformat(prices["generated"].replace("Z", "+00:00"))
    for slug, row in prices["items"].items():
        history = row["history"]
        stamps = [datetime.fromisoformat(h["time"].replace("Z", "+00:00")) for h in history]
        require(stamps == sorted(set(stamps)) and stamps[-1] <= end
                and (end - stamps[0]).total_seconds() < 72 * 3600
                and type(row.get("sample_count")) is int and row["sample_count"] == len(stamps)
                and row.get("three_day_avg") == round(sum(h["price"] for h in history) / len(stamps), 2),
                "Relic history mismatch: " + slug)
    rows = [r["urlName"] for r in decode(bodies["reward-items.json"]) if r.get("urlName")]
    observations = prices.get("observations")
    require(rows and len(rows) == len(set(rows)) and isinstance(observations, dict)
            and set(rows) == observations.keys(), "Relic quote coverage differs from tradable rewards")
    outcomes = Counter()
    for key, observation in observations.items():
        state = observation["state"]
        outcomes[state] += 1
        if "rankExcluded" in observation:
            outcomes["isolated"] += 1
            outcomes["excluded"] += observation["rankExcluded"]
        row = prices["items"].get(key)
        if state == "sampled":
            require(row and row.get("sampleState") == state and row.get("sampledAt") == observation["observedAt"],
                    "Relic sample and observation disagree")
        elif row:
            expected = "error-retained" if state == "error" else "insufficient-orders"
            require(row.get("sampleState") == expected, "Relic retained quote mislabeled")
    require(outcomes["error"] < len(rows), "Relic quotes have no valid observations")
    return outcomes


def item_quality(bodies):
    catalog = decode(bodies["wm-items.json"])
    rows = catalog["items"]
    ids = [r["id"] for r in rows]
    require(ids and len(set(ids)) == len(ids) and all(isinstance(i, str) and i.strip() for i in ids),
            "invalid or duplicate Item market ID")
    drops = decode(bodies["drops-index.json"])
    entries = drops["items"]
    require(isinstance(entries, dict) and entries and drops["count"] == len(entries)
            and catalog["count"] == len(rows), "Item catalog or drop counts disagree")
    return f"market_ids={len(ids)} drops={len(entries)}"


class Report:
    def __init__(self):
        self.lines = []
        self.failed = False
        self.partial_failures = set()

    def partial(self, label, error):
        key = (label, str(error))
        if key not in self.partial_failures:
            self.error(label, error)
            self.partial_failures.add(key)

    def add(self, status, label, message):
        self.failed |= status in ("FAIL", "UNKNOWN")
        row = f"{status} {label} {message}"
        self.lines.append(row)
        prefix = {"FAIL": "::error::", "UNKNOWN": "::error::",
                  "WARN": "::warning::"}.get(status, "")
        print(prefix + row, flush=True)

    def error(self, label, error):
        # Never echo HTTP response bodies, third-party messages or file contents.
        if isinstance(error, BrokenRelease):
            self.add("FAIL", label, str(error))
        elif isinstance(error, edge.PointerChanged):
            self.add("UNKNOWN", label, "pointer changed during readback")
        elif isinstance(error, Unverified):
            self.add("UNKNOWN", label, str(error))
        elif type(error) in (ValueError, RuntimeError, KeyError, TypeError):
            self.add("FAIL", label, "validation rejected " + type(error).__name__)
        else:
            self.add("UNKNOWN", label, type(error).__name__)

    def finish(self):
        if os.getenv("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
                print("### Read-only delivery and capture audit\n\n~~~", *self.lines, "~~~", sep="\n", file=fh)
        return int(self.failed)


def capacity_level(budget):
    ratios = (budget.parts / edge.MAX_PARTS, budget.largest / edge.MAX_FILE_PARTS,
              budget.pointer_bytes / edge.MAX_POINTER)
    return next((level for level in (95, 85, 75) if max(ratios) >= level / 100), 0)


def describe_age(value, now):
    if not isinstance(value, str):
        return "unknown"
    try:
        observed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if observed.tzinfo is None:
            return "unknown"
        minutes = int((now - observed).total_seconds() // 60)
        return "future" if minutes < -5 else f"{max(0, minutes)}m"
    except (ValueError, OverflowError):
        return "unknown"


def freshness(site, snap, report):
    now = datetime.now(timezone.utc)
    bodies = snap.bodies
    if site == "price":
        meta = decode(bodies["meta/latest.json"])
        avg = decode(bodies["meta/item-averages.json"])
        clocks = {"capture": meta.get("last_snapshot"), "generated": meta.get("generated"),
                  "item_baseline": avg.get("source", {}).get("captured_at")}
    elif site == "relic":
        prices = decode(bodies["prices.json"])
        obs = prices.get("observations", {})
        retained = [v.get("sampledAt") for v in prices["items"].values()
                    if v.get("sampleState") in ("error-retained", "insufficient-orders")]
        report.add("INFO", "relic/history", f"retained={len(retained)} "
                   f"oldest_retained_age={describe_age(min(filter(None, retained), default=None), now)}")
        clocks = {"observed": max((v["observedAt"] for v in obs.values()), default=None),
                  "sample": max((v["observedAt"] for v in obs.values() if v["state"]=="sampled"), default=None)}
    else:
        return
    clocks["published"] = snap.pointer.get("published_at")
    ages = {key: describe_age(value, now) for key, value in clocks.items()}
    # Warning only: allow two normal 4h cycles plus 1h of production time.
    stale = any(not v.endswith("m") or int(v[:-1]) > 540 for v in ages.values())
    report.add("WARN" if stale else "INFO", site + "/age",
               " ".join(f"{key}={value}" for key, value in ages.items()))


def delivery(site, snap, receipt, report):
    budget = snap.budget
    delta = "unknown" if receipt.previous_parts is None or not receipt.current else f"{budget.parts-receipt.previous_parts:+d}"
    level = capacity_level(budget)
    report.add("WARN" if level or budget.warnings else "OK", site + "/capacity",
               f"{budget.summary()} parts_delta={delta} threshold={level}% pressure={','.join(budget.warnings) or 'none'}")
    if snap.retries:
        report.add("WARN", site + "/network", f"recovered_reads={snap.retries}")
    evidence = (f"active={receipt.active} main={receipt.head} files={len(snap.bodies)} "
                f"slot={snap.pointer['snapshot']['slot']}")
    if site in ("price", "relic"):
        try:
            freshness(site, snap, report)
        except (KeyError, TypeError, ValueError, AttributeError):
            report.add("WARN", site + "/age", "timestamp evidence unavailable")
    if receipt.current:
        report.add("OK", site + "/Git", evidence)
    else:
        report.add("FAIL", site + "/Git", "latest Git content differs " + evidence)


_incidents = ContextVar("incidents", default=None)
MARKER = "Record snapshot transport incident"


def recent_incidents(api, current):
    root = "repos/AdminRoc/Ws-Web-assets/actions/"
    runs = api.get(root + "workflows/audit-data-delivery.yml/runs?branch=main&event=workflow_run&per_page=10")
    previous = sorted((r for r in runs["workflow_runs"] if r["id"] < current
                       and r["status"] == "completed" and r["conclusion"] in ("success", "failure")),
                      key=lambda r: r["id"], reverse=True)[:2]
    hits = []
    uncertain = []
    for run in previous:
        rid = run["id"]
        # The first automatic attempt remains evidence after a manual rerun.
        jobs = api.get(root + f"runs/{rid}/attempts/1/jobs")["jobs"]
        if len(jobs) != 1 or not jobs[0].get("steps"):
            raise Unverified("missing audit steps")
        steps = jobs[0]["steps"]
        marks = [s["conclusion"] for s in steps if s["name"] == MARKER]
        if marks == ["success"]:
            hits.append(rid)
        elif not marks:
            # Pre-rollout jobs cannot attest to recovered reads. A failed
            # comparison without a marker is not evidence of clean transport.
            if any(s["name"] == "Compare production steps, Git trees, capacity and live snapshots"
                   and s["conclusion"] == "failure" for s in steps):
                uncertain.append(rid)
        elif marks != ["skipped"]:
            uncertain.append(rid)
    if uncertain and not hits:
        raise Unverified(f"prior audit missing reliable transport evidence {uncertain}")
    return hits


def network_health(report, events):
    if not events:
        return
    counts = Counter(events)
    report.add("FAIL" if len(events) >= 2 else "WARN", "transport",
               "failed attempts (including recovered reads; see site outcomes) " + str(dict(counts)))
    if os.getenv("GITHUB_ACTIONS") != "true" or not os.getenv("GITHUB_OUTPUT"):
        return
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf8") as output:
        print("incident=true", file=output)
    try:
        hits = recent_incidents(Actions(time.monotonic() + 55), int(os.environ["GITHUB_RUN_ID"]))
        if hits:
            report.add("FAIL", "transport/recurring", f"also observed in automatic runs {hits}")
    except Exception as error:
        report.error("transport/history", error)


def read_live(site):
    deadline = time.monotonic() + 95
    timed_out = set()
    recovered = set()
    rescue = False

    def attempt(url, label, timeout):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Unverified("site read time budget")
        try:
            body = edge.read(url, label, min(remaining, timeout))
        except (OSError, IncompleteRead) as exc:
            events = _incidents.get()
            if events is not None:
                status = str(exc.code) if isinstance(exc, HTTPError) else type(exc).__name__
                stage = (exc.headers or {}).get("X-WFS-Stage") if isinstance(exc, HTTPError) else None
                detail = ""
                if stage == "chunk-read":
                    part = exc.headers.get("X-WFS-Failed-Part", "")
                    ms = exc.headers.get("X-WFS-Read-Ms", "")
                    if re.fullmatch(r"[0-9]{1,2}", part) and re.fullmatch(r"[0-9]{1,6}", ms):
                        detail = f" part={part} kv_ms={ms}"
                events.append(f"{site}/{label}/{status}/{stage if stage in edge.STAGES else 'unmarked'}{detail}")
            raise
        if body.lstrip().startswith(b"<"):
            raise Unverified("expected snapshot data, received markup")
        return body

    def fetch(url, label, timeout):
        nonlocal rescue
        # The pinned client has already backed off. Do not start another slow
        # read when the remaining site budget cannot cover one KV timeout.
        if url in timed_out and deadline - time.monotonic() < 16:
            raise Unverified("insufficient budget for KV timeout recovery")
        try:
            body = attempt(url, label, timeout)
        except HTTPError as exc:
            # The pinned reader retries two different reads once each. Only
            # supplement an exhausted budget after BOTH retries succeeded.
            h = exc.headers or {}
            span = re.fullmatch(r"start=(\d+) count=(\d+)", label)
            part, ms = h.get("X-WFS-Failed-Part", ""), h.get("X-WFS-Read-Ms", "")
            if (not span or exc.code != 503 or h.get("Retry-After") is not None
                    or h.get("X-WFS-Stage") != "chunk-read"
                    or not re.fullmatch(r"[0-9]{1,2}", part)
                    or not re.fullmatch(r"[0-9]{5,6}", ms) or int(ms) < 14500
                    or int(part) not in range(int(span[1]), int(span[1])+int(span[2]))
                    or url in timed_out):
                raise
            timed_out.add(url)
            print(f"  {site} {label} KV timeout part={part} elapsed_ms={ms}", flush=True)
            if rescue or len(recovered) != 2 or deadline - time.monotonic() < 22:
                raise
            rescue = True
            exc.close()
            print(f"  {label} KV timeout after two recovered reads; final same-range check", flush=True)
            time.sleep(4)
            return attempt(url, label, timeout)
        if url in timed_out:
            recovered.add(url)
        return body

    result = edge.read_snapshot(site, True, fetch)
    if rescue:
        result = result._replace(retries=result.retries + 1)
    if time.monotonic() > deadline:
        raise Unverified("site read time budget")
    return result


PUBLISHERS = {
    "item": ("sync-item-kv",),
    "price": ("fetch-snapshots",),
    "relic": ("update-data", "monitor-relic-dates"),
}


def reconcile(site, snap, receipt, states, watched, report, deadline):
    """A pending workflow buys time, never a successful audit result."""
    if not receipt.current and not 0 <= receipt.age_seconds < 1800:
        return snap, receipt
    price_id = states.get("fetch-snapshots", (None, False))[0]
    if receipt.current and (site != "price" or str(price_id) == snap.pointer["data_revision"]):
        return snap, receipt

    # Initial Actions scan may predate a dispatch. Only poll workflows that
    # actually publish this site. Keep immutable completed job receipts cached.
    check_quality(site, snap, states, report, final=False)
    if snap.budget.warnings or snap.retries:
        report.add("WARN", site + "/initial", f"pressure={snap.budget.warnings} retries={snap.retries}")
    tasks = [t for t in JOBS if t.workflow in PUBLISHERS[site]]
    if not tasks or any(task.workflow not in states for task in tasks):
        raise Unverified("initial publication evidence unavailable")
    api = Actions(min(deadline, time.monotonic() + 310))
    report.add("PENDING", site + "/Git", f"checking transition active={receipt.active} main={receipt.head}")
    for pause in (0, 20, 45, 65, 65, 65):
        if time.monotonic() + pause >= api.deadline:
            raise Unverified("publication reconciliation deadline")
        if pause:
            time.sleep(pause)
        api.refresh_runs()
        busy = False
        for task in tasks:
            attempts = watched.setdefault(task.workflow, set())
            rid, status, running, _ = latest(task, api, datetime.now(timezone.utc), watched=attempts,
                                              on_partial=report.partial)
            states[task.workflow] = (rid, running)
            busy |= running or bool(attempts)
            if attempts:
                report.add("INFO", task.workflow, f"waiting for run/attempt {sorted(attempts)}")
            if status == "retained-quotes":
                report.add("FAIL", task.workflow, f"run={rid} retained-quotes")
        if busy:
            continue
        if time.monotonic() >= api.deadline:
            raise Unverified("publisher evidence exceeded deadline")
        # Allow a single short propagation window when the run just ended.
        if not pause:
            continue
        fresh = read_live(site)
        final = git_receipt(site, fresh, time.monotonic() + 60)
        report.add("INFO", site + "/recheck", f"active={final.active} main={final.head}")
        return fresh, final
    raise BrokenRelease("publication still unfinished at end of bounded recheck")


def check_quality(site, snap, states, report, *, final=True):
    try:
        if site == "price":
            run = states.get("fetch-snapshots", (None, False))
            counts = price_quality(snap, run[0] if final else None, report)
            report.add("OK", site + "/capture", counts)
        elif site == "relic":
            results = relic_quality(snap.bodies)
            if results["isolated"]:
                report.add("WARN", "relic/rank-isolation",
                           f"items={results['isolated']} excluded_orders={results['excluded']}")
            report.add("FAIL" if results["error"] else "OK", site + "/quotes",
                       f"sampled={results['sampled']} insufficient={results['insufficient-orders']} errors={results['error']}")
        else:
            report.add("OK", site + "/catalog", item_quality(snap.bodies))
    except Exception as error:
        report.error(site + "/quality", error)


def main():
    events = []
    token = _incidents.set(events)
    report = Report()
    try:
        audit(report)
    finally:
        _incidents.reset(token)
        network_health(report, events)
    return report.finish()


def compare_identities(item, price, report):
    # These producers have independent cadences. A new slug alone is not corruption.
    rows = decode(item.bodies["wm-items.json"])["items"]
    mapping = {row["slug"]: row["id"] for row in rows}
    require(len(mapping) == len(rows) == len(set(mapping.values())), "Item identity collision")
    ids = decode(price.bodies["meta/wm-identities.json"])["items"]
    metadata = decode(price.bodies["meta/items.json"])["items"]
    active = {slug: ids[slug] for slug, meta in metadata.items()
              if not meta.get("wm_deleted")}
    require(len(active) == len(set(active.values())), "Price identity collision")
    shared = active.keys() & mapping.keys()
    conflicts = sum(active[key] != mapping[key] for key in shared)
    drift = len(active.keys() ^ mapping.keys())
    def limit(row):
        value = row.get("maxRank")
        require(value is None or (type(value) is int and value >= 0), "invalid rank limit")
        return value or 0

    limits = {uid: limit(metadata[slug]) for slug, uid in active.items()}
    changed = [row["id"] for row in rows if row["id"] in limits and limit(row) != limits[row["id"]]]
    if changed:
        report.add("WARN", "item-price/rank", f"different_limits={len(changed)} "
                   f"sample_ids={','.join(uid for uid in changed[:5] if re.fullmatch('[0-9a-f]{24}',uid))}")
    report.add("FAIL" if conflicts else "WARN" if drift else "OK", "item-price/identity",
               f"shared={len(shared)} conflicting_ids={conflicts} unmatched_slugs={drift}")


def audit(report):
    observed = {}
    states = {}
    watched = {}
    api = Actions(time.monotonic() + 110)
    now = datetime.now(timezone.utc)
    for task in JOBS:
        try:
            rid, status, pending, skips = latest(task, api, now, watched=watched.setdefault(task.workflow, set()),
                                                   on_partial=report.partial)
            states[task.workflow] = (rid, pending)
            if status == "partial":
                continue  # Already reported as FAIL. Still compare the published bytes.
            level = "FAIL" if status == "retained-quotes" else "OK"
            report.add(level, task.workflow, f"run={rid} {status} newer_in_progress={pending} excluded={','.join(skips) or 'none'}")
        except Exception as error:
            report.error(task.workflow, error)

    # Reserve room in the 20-minute step for final snapshot/Git reads and
    # the other sites, even when an earlier publication is stuck.
    deadline = time.monotonic() + 680
    for site in edge.SITES:
        try:
            try:
                snap = read_live(site)
            except edge.PointerChanged:
                report.add("WARN", site + "/snapshot", "pointer switched; restarting complete read once")
                snap = read_live(site)
        except Exception as error:
            report.error(site + "/snapshot", error)
            continue
        try:
            receipt = git_receipt(site, snap, time.monotonic() + 60)
        except Exception as error:
            # The KV inventory remains useful if Git is rate-limited or unreachable.
            report.add("WARN" if snap.budget.warnings else "OK", site + "/capacity",
                       snap.budget.summary() + " parts_delta=unknown")
            report.error(site + "/Git", error)
            check_quality(site, snap, states, report)
            continue
        try:
            snap, receipt = reconcile(site, snap, receipt, states, watched, report, deadline)
        except Exception as error:
            # The original snapshot was checked before the wait. Never
            # compare that old capture with a newer producer's run ID.
            report.add("WARN" if snap.budget.warnings else "INFO", site + "/capacity",
                       snap.budget.summary() + " parts_delta=unknown")
            report.error(site + "/Git", error)
            continue
        delivery(site, snap, receipt, report)
        check_quality(site, snap, states, report)
        if site in ("item", "price") and receipt.current:
            observed[site] = snap
    if len(observed) == 2:
        try:
            compare_identities(observed["item"], observed["price"], report)
        except Exception as error:
            report.error("item-price/identity", error)
    elif {"item", "price"} <= set(edge.SITES):
        report.add("WARN", "item-price/identity", "comparison deferred until both releases are verified")


if __name__ == "__main__":
    raise SystemExit(main())

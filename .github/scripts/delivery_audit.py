"""Independent, read-only reconciliation. No dispatch, producer execution, checkout writes or KV token."""
import json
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


def price_quality(snapshot, run_id):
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
    return counts


def relic_quality(bodies):
    prices, summary, categories = [decode(bodies[k]) for k in quotes.QUOTE_FILES]
    quotes.validate_quotes(prices, summary, categories)
    rows = [r["urlName"] for r in decode(bodies["reward-items.json"]) if r.get("urlName")]
    observations = prices.get("observations")
    require(rows and len(rows) == len(set(rows)) and isinstance(observations, dict)
            and set(rows) == observations.keys(), "Relic quote coverage differs from tradable rewards")
    outcomes = Counter()
    for key, observation in observations.items():
        state = observation["state"]
        outcomes[state] += 1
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

    def add(self, status, label, message):
        self.failed |= status in ("FAIL", "UNKNOWN")
        row = f"{status} {label} {message}"
        self.lines.append(row)
        prefix = {"FAIL": "::error::", "UNKNOWN": "::error::",
                  "WARN": "::warning::", "PENDING": "::warning::"}.get(status, "")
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


def delivery(site, snap, receipt, report, pending):
    budget = snap.budget
    delta = "unknown" if receipt.previous_parts is None or not receipt.current else f"{budget.parts-receipt.previous_parts:+d}"
    report.add("WARN" if budget.warnings else "OK", site + "/capacity",
               f"{budget.summary()} parts_delta={delta} pressure={','.join(budget.warnings) or 'none'}")
    if snap.retries:
        report.add("WARN", site + "/network", f"recovered_reads={snap.retries}")
    evidence = (f"active={receipt.active} main={receipt.head} files={len(snap.bodies)} "
                f"slot={snap.pointer['snapshot']['slot']}")
    if receipt.current:
        report.add("OK", site + "/Git", evidence)
    elif pending and 0 <= receipt.age_seconds < 1800:
        report.add("PENDING", site + "/Git", "recent revision in flight " + evidence)
    else:
        report.add("FAIL", site + "/Git", "latest Git content differs " + evidence)


def read_live(site):
    deadline = time.monotonic() + 95

    def fetch(url, label, timeout):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Unverified("site read time budget")
        return edge.read(url, label, min(remaining, timeout))

    result = edge.read_snapshot(site, True, fetch)
    if time.monotonic() > deadline:
        raise Unverified("site read time budget")
    return result


def main():
    report = Report()
    states = {}
    api = Actions(time.monotonic() + 110)
    now = datetime.now(timezone.utc)
    for task in JOBS:
        try:
            rid, status, pending, skips = latest(task, api, now)
            states[task.workflow] = (rid, pending)
            level = "WARN" if status == "retained-quotes" else "OK"
            report.add(level, task.workflow, f"run={rid} {status} newer_in_progress={pending} excluded={','.join(skips) or 'none'}")
        except Exception as error:
            report.error(task.workflow, error)

    for site in edge.SITES:
        pending = any(states.get(t.workflow, (None, False))[1] for t in JOBS if t.site == site
                      and t.workflow not in ("harvest-icons", "harvest-wiki-icons", "publish-runtime-data"))
        try:
            snap = read_live(site)
        except Exception as error:
            report.error(site + "/snapshot", error)
            continue
        try:
            receipt = git_receipt(site, snap, time.monotonic() + 60)
            delivery(site, snap, receipt, report, pending)
        except Exception as error:
            # The KV inventory remains useful if Git is rate-limited or unreachable.
            report.add("WARN" if snap.budget.warnings else "OK", site + "/capacity",
                       snap.budget.summary() + " parts_delta=unknown")
            report.error(site + "/Git", error)
        try:
            if site == "price":
                run = states.get("fetch-snapshots", (None, False))
                counts = price_quality(snap, None if run[1] else run[0])
                report.add("OK", site + "/capture", counts)
            elif site == "relic":
                results = relic_quality(snap.bodies)
                report.add("WARN" if results["error"] else "OK", site + "/quotes",
                           f"sampled={results['sampled']} insufficient={results['insufficient-orders']} errors={results['error']}")
            else:
                report.add("OK", site + "/catalog", item_quality(snap.bodies))
        except Exception as error:
            report.error(site + "/quality", error)
    return report.finish()


if __name__ == "__main__":
    raise SystemExit(main())

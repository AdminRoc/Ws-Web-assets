"""Commit only the owning producer's files and a matching v1 manifest to Assets."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

import publish_item_release_pointer as publisher
from sync_item_artifacts import read_json, validate_release_identity

ROOT = publisher.ROOT
RELEASE = publisher.RELEASE_PATH
FAMILIES = {
    "catalog": {"wm-items", "drops-index"},
    "translations": {"item-i18n-harvest"},
    "names": {"item-names-zh"},
    "pinyin": {"pinyin-map"},
    "auctions": {"auction-attrs-riven", "auction-weapons-lich", "auction-weapons-riven",
                 "auction-weapons-sister"},
}


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root, timeout=60).decode().strip()


def check_target(root):
    if (os.environ.get("GITHUB_REPOSITORY") != publisher.REPOSITORY
            or os.environ.get("GITHUB_REF") != "refs/heads/main"
            or git(root, "branch", "--show-current") != "main"
            or git(root, "remote", "get-url", "--push", "--all", "origin") not in
            {"https://github.com/" + publisher.REPOSITORY + suffix for suffix in ("", ".git")}):
        raise SystemExit("Refusing a non-Assets main target")


def verify_base(root, base):
    if git(root, "rev-parse", "HEAD") != base or git(root, "diff", "--cached", "--name-only"):
        raise SystemExit("Unexpected base or pre-staged changes")
    contract = read_json(root / "item-artifact-contract.json")
    if (contract["asset_repository"] != "Ws-Web-assets" or any(
            item.get("source_repository") != contract["asset_repository"]
            or item["source_path"] != item["asset_path"]
            for item in contract["artifacts"])):
        raise SystemExit("Every item artifact must be owned by Assets")
    release = json.loads(git(root, "show", base + ":" + RELEASE))
    validate_release_identity(release, contract)
    for key, entry in release["artifacts"].items():
        raw = subprocess.check_output(["git", "show", base + ":" + entry["path"]], cwd=root, timeout=30)
        if len(raw) != entry["bytes"] or publisher.sha(raw) != entry["sha256"]:
            raise SystemExit("Committed Item baseline checksum mismatch: " + key)
    return release


def retain_search_keys(previous, candidate):
    # A character can disappear from the current input text while still being
    # searchable in history. Preserve only previously verified readings.
    if not isinstance(candidate, dict) or not candidate:
        raise SystemExit("Empty pinyin candidate")
    for key, readings in candidate.items():
        if (len(key) != 1 or not isinstance(readings, list) or not readings
                or not all(isinstance(r, str) and r.isascii() and r.isalpha() for r in readings)):
            raise SystemExit("Invalid pinyin mapping")
    return {**previous, **candidate}


def prepare(root, family, base):
    prior = verify_base(root, base)
    allowed = {prior["artifacts"][key]["path"] for key in FAMILIES[family]}
    changed = set(git(root, "diff", "--name-only", "--no-renames", "HEAD").splitlines())
    if not changed <= allowed:
        raise SystemExit("Producer changed files outside its declared family")
    if family == "pinyin" and changed:
        path = prior["artifacts"]["pinyin-map"]["path"]
        old = json.loads(git(root, "show", base + ":" + path))
        mapping = retain_search_keys(old, read_json(root / path))
        if old == mapping:
            print("No new pinyin readings. Retaining committed mappings.")
            return None
        else:
            raw = json.dumps(mapping, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            (root / path).write_bytes((raw + "\n").encode())
    if not changed:
        print("No data changes. Keeping the verified Assets release.")
        return None
    for tool in ("sync_item_artifacts.py", "validate_item_artifacts.py"):
        subprocess.run([sys.executable, "-B", str(ROOT / "tools" / tool), "--source-root", "."],
                       cwd=root, check=True, stdout=subprocess.DEVNULL)
    release = read_json(root / RELEASE)
    payloads = {"item-release.json": (root / RELEASE).read_bytes()}
    for key, entry in release["artifacts"].items():
        path = entry["path"]
        raw = (root / path).read_bytes()
        if path not in changed and entry != prior["artifacts"][key]:
            raise SystemExit("Unexpected Item artifact change: " + key)
        if not json.loads(raw):
            raise SystemExit("Refusing empty Item artifact: " + key)
        payloads[path.removeprefix("data/item/")] = raw
    publisher.plan_snapshot(None, payloads, dict(release, assets_revision="0"*40, generation="9"*20))
    paths = sorted(changed | {RELEASE})
    git(root, "add", "--", *paths)
    git(root, "diff", "--cached", "--check")
    if set(git(root, "diff", "--cached", "--name-only").splitlines()) != set(paths):
        raise SystemExit("Incomplete Item transaction")
    for path in paths:
        blob = subprocess.check_output(["git", "show", ":" + path], cwd=root, timeout=30)
        if blob != payloads[path.removeprefix("data/item/")]:
            raise SystemExit("Staged Item bytes changed: " + path)
    git(root, "commit", "-m", f"data: publish Item {family} and release manifest [skip ci]")
    return git(root, "rev-parse", "HEAD")


def remote_head(root):
    line = git(root, "ls-remote", "--exit-code", "origin", "refs/heads/main")
    sha, ref = line.split()
    if ref != "refs/heads/main":
        raise SystemExit("Cannot prove Assets main")
    return sha


def send_commit(root, head):
    return subprocess.run(["git", "push", "origin", head + ":refs/heads/main"],
                          cwd=root, timeout=120).returncode


def push(root, base, head):
    if remote_head(root) != base or git(root, "rev-parse", head + "^") != base:
        raise SystemExit("Assets main advanced. Refusing to rebase generated files.")
    try:
        send_commit(root, head)
    except (OSError, subprocess.TimeoutExpired):
        print("Push unconfirmed. Checking exact remote commit without replay.")
    if remote_head(root) != head:
        raise SystemExit("Assets push not confirmed. Inspect remote main before retry.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("family", choices=FAMILIES)
    args = parser.parse_args()
    check_target(ROOT)
    base = git(ROOT, "rev-parse", "HEAD")
    git(ROOT, "config", "user.name", "github-actions[bot]")
    git(ROOT, "config", "user.email", "github-actions[bot]@users.noreply.github.com")
    head = prepare(ROOT, args.family, base)
    if head:
        subprocess.run([sys.executable, "-B", ".github/scripts/harvest_icons.py"], cwd=ROOT, check=True)
        subprocess.run([sys.executable, "-B", ".github/scripts/verify_item_consumer_loader.py"],
                       cwd=ROOT, check=True, env={**os.environ, "ITEM_SITE_ROOT": publisher.ENDPOINT})
        check_target(ROOT)
        push(ROOT, base, head)
    release = read_json(ROOT / RELEASE)
    receipt = f"Assets {head or base} / Item {release['release_id']} / changed={bool(head)}"
    print(receipt)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
        print(receipt, file=stream)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        print("changed=" + str(bool(head)).lower(), file=stream)


if __name__ == "__main__":
    main()

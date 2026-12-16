"""Compare a complete, verified public snapshot to immutable Git blobs, without a working tree."""
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass

import check_edge as edge

REPOS = {"item": "Ws-Web-assets", "relic": "Ws-Web-relic-data", "price": "Ws-Web-price-data"}


class BrokenRelease(ValueError):
    """Only use fixed diagnostics here. Never print data or untrusted paths."""


class Unverified(RuntimeError):
    """The remote evidence was incomplete."""


@dataclass(frozen=True)
class GitReceipt:
    head: str
    active: str
    current: bool
    previous_parts: int | None
    age_seconds: int


def paths(site, bodies):
    def path(name):
        if site == "item":
            return name if name == "manifest.json" else "data/item/" + name
        return "data/" + name

    return {path(k): v for k, v in bodies.items()}


def blobs(files):
    # Git object IDs bind the verified SHA-256 payloads to the actual committed bytes.
    return {key: hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest() for key, raw in files.items()}


def manifest_parts(site, raw):
    doc = json.loads(raw, object_pairs_hook=edge.unique_object)
    entries = list(doc["artifacts" if site == "item" else "files"].values())
    if site == "price":
        entries.extend(doc["indexes"].values())
    sizes = [len(raw)] + [entry["bytes"] for entry in entries]
    if any(type(n) is not int or n < 1 for n in sizes):
        raise Unverified("invalid previous manifest")
    return sum((n + edge.CHUNK_BYTES - 1) // edge.CHUNK_BYTES for n in sizes)


def git_receipt(site, snapshot, deadline, *, run=subprocess.run):
    active = snapshot.pointer["assets_revision" if site == "item" else "commit_sha"]
    if not re.fullmatch("[0-9a-f]{40}", active):
        raise BrokenRelease("invalid active Git revision")
    manifest = "data/item/item-release.json" if site == "item" else "data/release-manifest.json"
    expected = blobs(paths(site, snapshot.bodies))
    if manifest not in expected or len(expected) != len(snapshot.pointer["snapshot"]["files"]):
        raise BrokenRelease("complete snapshot required")
    with tempfile.TemporaryDirectory() as folder:
        def git(*args):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Unverified("Git time budget")
            result = run(["git", *args], cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         timeout=min(40, remaining), check=False,
                         env={k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
                         | {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"})
            if result.returncode:
                raise Unverified("Git " + args[0] + " unavailable")
            return result.stdout

        def matches(revision):
            # Never let manifest input choose a ref, pathspec, command or filesystem path.
            rows = git("ls-tree", "-rz", revision, "--", "data", "manifest.json").split(b"\0")
            tree = {}
            for row in filter(None, rows):
                info, name = row.split(b"\t", 1)
                mode, kind, oid = info.split()
                if mode == b"100644" and kind == b"blob":
                    tree[name.decode()] = oid.decode()
            return all(tree.get(k) == v for k, v in expected.items())

        git("init", "-q", "--bare")
        git("remote", "add", "origin", "https://github.com/AdminRoc/" + REPOS[site] + ".git")
        # Fetch trees, not thousands of PNGs or the full Price history. A shallow
        # boundary cannot certify missing ancestry or serve as a previous release.
        git("fetch", "-q", "--no-tags", "--filter=blob:none", "--depth=32", "origin", "refs/heads/main")
        head = git("rev-parse", "FETCH_HEAD").decode().strip()
        if not re.fullmatch("[0-9a-f]{40}", head):
            raise Unverified("invalid Git head")
        if head != active:
            git("merge-base", "--is-ancestor", active, head)
        if not matches(active):
            raise BrokenRelease("active files differ from the pinned Git tree")
        current = head == active or matches(head)
        history = git("log", "-2", "--format=%H %ct", head, "--", manifest).decode().splitlines()
        if not history:
            raise Unverified("no Git release history")
        age = int(time.time()) - int(history[0].split()[1])
        previous = None
        if len(history) > 1:
            prior = history[1].split()[0]
            if git("rev-list", "--parents", "-1", prior).decode().split()[1:]:
                previous = manifest_parts(site, git("show", prior + ":" + manifest))
        return GitReceipt(head, active, current, previous, age)

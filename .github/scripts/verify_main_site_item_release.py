#!/usr/bin/env python3
"""Verify that Maker-served main-site item artifacts match one committed release."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from github_read import http_failure, monotonic_deadline, transport_failure, within


PUBLIC_BASE = "https://wfspeed.run/data/item/"
ARTIFACTS = ("wm-items.json", "drops-index.json")
REPOSITORY = "AdminRoc/Ws-Web"
GIT_REMOTE = f"https://github.com/{REPOSITORY}.git"
GIT_REF = "refs/remotes/authority/main"


class AuthorityUnavailable(ValueError):
    """A missing proof is separate from an observed byte mismatch."""


class GitHistory:
    def __init__(self, directory):
        self.directory = directory
        self.initialized = False

    def git(self, deadline, stage, *args, allow_missing=False, binary=False):
        started = time.monotonic()
        try:
            result = subprocess.run(
                ["git", "-C", str(self.directory), *args], capture_output=True, text=not binary,
                timeout=within(deadline, 55),
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"},
            )
        except subprocess.TimeoutExpired:
            raise AuthorityUnavailable(f"Git {stage} timeout elapsed={time.monotonic() - started:.1f}s") from None
        except (OSError, RuntimeError):
            raise AuthorityUnavailable(f"Git {stage} unavailable elapsed={time.monotonic() - started:.1f}s") from None
        if allow_missing and result.returncode == 1:
            return None
        if result.returncode != 0:
            raise AuthorityUnavailable(
                f"Git {stage} unavailable exit={result.returncode} elapsed={time.monotonic() - started:.1f}s"
            )
        return result.stdout if binary else result.stdout.strip()

    def initialize(self, deadline):
        if not self.initialized:
            self.git(deadline, "init", "init", "--bare", "--quiet")
            self.git(deadline, "set authority", "remote", "add", "authority", GIT_REMOTE)
            self.initialized = True

    def pin_source(self, source, deadline):
        if not re.fullmatch(r"[0-9a-f]{40}", source):
            raise AuthorityUnavailable("Invalid source commit")
        self.initialize(deadline)
        self.git(
            deadline, "fetch source commit", "-c", "protocol.version=2", "fetch", "--no-tags", "--quiet",
            "--filter=blob:none", "--depth=1", "authority", source,
        )
        if self.git(deadline, "source identity", "rev-parse", "--verify", "FETCH_HEAD^{commit}") != source:
            raise AuthorityUnavailable("Pinned source did not resolve to the requested commit")

    def latest_descendant(self, source, deadline):
        if not re.fullmatch(r"[0-9a-f]{40}", source):
            raise AuthorityUnavailable("Invalid source commit")
        self.initialize(deadline)
        shallow = self.git(deadline, "history depth", "rev-parse", "--is-shallow-repository")
        if shallow not in ("true", "false"):
            raise AuthorityUnavailable("Git history depth is unknown")
        deepen = ["--unshallow"] if shallow == "true" else []
        self.git(
            deadline, "fetch main", "-c", "protocol.version=2", "fetch", "--no-tags", "--quiet",
            "--filter=tree:0", *deepen, "authority", "+refs/heads/main:" + GIT_REF,
        )
        if self.git(deadline, "history depth", "rev-parse", "--is-shallow-repository") != "false":
            raise AuthorityUnavailable("Git history remains shallow or unknown")
        head = self.git(deadline, "main tip", "rev-parse", "--verify", GIT_REF + "^{commit}")
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            raise AuthorityUnavailable("Git main did not resolve to a full commit")
        if head == source:
            return None
        ancestor = self.git(
            deadline, "source commit ancestry", "merge-base", "--is-ancestor", source, head, allow_missing=True
        )
        return head if ancestor is not None else None

    def artifacts(self, commit, deadline):
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise AuthorityUnavailable("Invalid artifact commit")
        payloads = {}
        for name in ARTIFACTS:
            raw = self.git(
                deadline, f"read {name}", "cat-file", "blob", f"{commit}:data/item/{name}", binary=True
            )
            try:
                validate_payload(name, raw)
            except (ValueError, UnicodeError):
                raise AuthorityUnavailable(f"Pinned {name} failed artifact validation") from None
            payloads[name] = raw
        return payloads


def validate_payload(name, payload):
    document = json.loads(payload.decode("utf-8"))
    items = document.get("items") if isinstance(document, dict) else None
    if name == "wm-items.json":
        if not isinstance(items, list) or document.get("count") != len(items) or len(items) < 1500:
            raise ValueError("public item manifest is incomplete")
        ids = [str(item.get("id") or "") for item in items if isinstance(item, dict)]
        slugs = [str(item.get("slug") or "") for item in items if isinstance(item, dict)]
        if len(ids) != len(items) or any(not item_id for item_id in ids) or len(set(ids)) != len(ids):
            raise ValueError("public item manifest has missing or duplicate stable IDs")
        if any(not slug for slug in slugs) or len(set(slugs)) != len(slugs):
            raise ValueError("public item manifest has missing or duplicate slugs")
    elif name == "drops-index.json":
        if not isinstance(items, dict) or document.get("count") != len(items) or len(items) < 2000:
            raise ValueError("public official drop index is incomplete")


def fetch(url, timeout=30):
    started = time.monotonic()
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "User-Agent": "wfspeed-item-release-verifier/1.0",
        },
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, response.read(), response.headers, ""
    except HTTPError as error:
        with error:
            return error.code, b"", error.headers, str(http_failure(error))
    except (OSError, HTTPException) as error:
        return 0, b"", {}, f"{transport_failure(error)} elapsed={time.monotonic() - started:.1f}s"


def check_once(expected, observation=None, deadline=float("inf")):
    mismatches = []
    for name, (expected_hash, expected_bytes) in expected.items():
        started = time.monotonic()
        status, payload, headers, error = fetch(PUBLIC_BASE + name, timeout=within(deadline, 30))
        actual_hash = hashlib.sha256(payload).hexdigest() if payload else "-"
        matched = False
        if status == 200:
            try:
                validate_payload(name, payload)
            except (UnicodeError, ValueError):
                state = "invalid-artifact"
            else:
                if observation is not None:
                    observation[name] = payload
                matched = actual_hash == expected_hash and len(payload) == expected_bytes
                state = "matched" if matched else "byte-mismatch"
        else:
            state = "unavailable"
        cache = headers.get("EO-Cache-Status", "-") if headers else "-"
        age = headers.get("Age", "-") if headers else "-"
        print(
            f"{name} http={status} state={state} elapsed={time.monotonic() - started:.1f}s "
            f"bytes={len(payload)}/{expected_bytes} sha256={actual_hash[:12]}/{expected_hash[:12]} "
            f"edge_cache={cache if re.fullmatch(r'[A-Za-z_-]{1,30}', cache) else '-'} "
            f"age={age if age.isascii() and age.isdecimal() and len(age) <= 12 else '-'}"
            + (f" detail={error}" if error else ""),
            flush=True,
        )
        if not matched:
            mismatches.append(name)
    return mismatches


def verified_successor(source_sha, observation, history, cache, deadline):
    if set(observation) != set(ARTIFACTS):
        return None
    candidate = history.latest_descendant(source_sha, deadline)
    if candidate is None:
        return None
    if candidate not in cache:
        payloads = history.artifacts(candidate, deadline)
        cache.clear()
        cache[candidate] = payloads
    return candidate if cache[candidate] == observation else None


def parse_expected(args):
    if not re.fullmatch(r"[0-9a-f]{40}", args.source_sha, re.I):
        raise ValueError("source SHA must be a full 40-character commit hash")
    expected = {}
    for name, digest, size in (
        ("wm-items.json", args.wm_sha256, args.wm_bytes),
        ("drops-index.json", args.drops_sha256, args.drops_bytes),
    ):
        if not digest and size is None:
            continue
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest, re.I):
            raise ValueError("artifact SHA-256 is malformed")
        if type(size) is not int or size < 1:
            raise ValueError("artifact byte length must be positive")
        expected[name] = (digest.lower(), size)
    return expected


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--wm-sha256")
    parser.add_argument("--wm-bytes", type=int)
    parser.add_argument("--drops-sha256")
    parser.add_argument("--drops-bytes", type=int)
    parser.add_argument("--initial-delay", type=int, default=1860)
    parser.add_argument("--max-wait", type=int, default=600)
    parser.add_argument("--interval", type=int, default=60)
    args = parser.parse_args()
    if args.initial_delay < 0 or args.max_wait < 0 or args.interval < 1:
        raise SystemExit("delay/wait must be non-negative and interval must be positive")
    with tempfile.TemporaryDirectory(prefix="wfspeed-item-authority-") as temp:
        return verify(args, GitHistory(Path(temp)))


def verify(args, history):
    try:
        expected = parse_expected(args)
        source_sha = args.source_sha.lower()
        source_deadline = monotonic_deadline(120)
        history.pin_source(source_sha, source_deadline)
        baseline = history.artifacts(source_sha, source_deadline)
        pinned = {name: (hashlib.sha256(raw).hexdigest(), len(raw)) for name, raw in baseline.items()}
        if expected and expected != pinned:
            raise ValueError("The supplied digests do not describe the reviewed Ws-Web commit")
        expected = pinned
    except (ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from error

    print(f"Verifying main-site artifacts for Ws-Web source {source_sha}", flush=True)
    print(
        "Expected SHA-256 prefixes: "
        + ", ".join("%s=%s" % (name, value[0][:12]) for name, value in expected.items()),
        flush=True,
    )
    if args.initial_delay:
        print("Waiting %d seconds for Maker deployment and the configured cache TTL." % args.initial_delay, flush=True)
        time.sleep(args.initial_delay)

    # A single check is still allowed when --max-wait=0. A check that has
    # started has a bounded I/O budget, including both files and Git ancestry.
    deadline = monotonic_deadline(args.max_wait or 120)
    cache = {}
    last_state = "unavailable"
    for attempt in range(1, args.max_wait // args.interval + 2):
        print(f"Public item artifact readback attempt {attempt}", flush=True)
        check_deadline = min(monotonic_deadline(120), deadline)
        try:
            observation = {}
            if not check_once(expected, observation, check_deadline):
                print("Main-site public item artifacts match the committed Ws-Web source.", flush=True)
                return 0
            if set(observation) == set(ARTIFACTS):
                successor = verified_successor(source_sha, observation, history, cache, check_deadline)
                if successor:
                    print(f"Expected {source_sha} was superseded by complete authoritative {successor}.", flush=True)
                    return 0
                last_state = "valid bytes differ from a verified release pair"
            else:
                last_state = "one or more public files unavailable or invalid"
        except (AuthorityUnavailable, RuntimeError) as error:
            last_state = "release authority unavailable"
            print(f"Release evidence unavailable: {error}", flush=True)
        remaining = deadline - time.monotonic()
        if not args.max_wait or remaining <= args.interval:
            break
        time.sleep(args.interval)
    raise SystemExit(f"Main-site public item release is unverified: {last_state}.")


if __name__ == "__main__":
    raise SystemExit(main())

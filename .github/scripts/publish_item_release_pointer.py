#!/usr/bin/env python3
"""Publish a verified, bounded Item snapshot to EdgeOne Makers KV."""
import argparse
import base64
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from sync_item_artifacts import read_json, validate_release_identity

REPOSITORY = "AdminRoc/Ws-Web-assets"
RELEASE_PATH = "data/item/item-release.json"
ENDPOINT = "https://item.wfspeed.run"
KEY = "item_release_meta"
CHUNK_BYTES = 512 * 1024
SLOT_CHUNKS = 64
REJECTED_WRITES = (400, 401, 403, 409, 413, 429, 509)


class ActiveSnapshotDamage(SystemExit):
    """The active generation is readable but its advertised bytes are damaged."""


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def edge_stage(error):
    value = (getattr(error, "headers", None) or {}).get("X-WFS-Stage")
    allowed = {"kv-read", "base-read", "slot-cooldown", "chunk-body", "chunk-write", "chunk-read",
               "chunk-decode", "chunk-ready", "pointer-write", "validate"}
    return value if value in allowed else "unmarked"


def retry_delay(hint, minimum):
    if not hint:
        return minimum
    try:
        hint = hint.strip()
        if hint.isascii() and hint.isdecimal():
            return max(minimum, int(hint))
        until = parsedate_to_datetime(hint)
        if until.tzinfo is None:
            raise ValueError
        return max(minimum, until.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, OSError):
        raise SystemExit("Invalid Retry-After") from None


def active_base(previous):
    # These production sites have already cut over. A missing pointer cannot
    # prove that slot A is safe to overwrite.
    snapshot = (previous or {}).get("snapshot") or {}
    generation = str((previous or {}).get("generation", ""))
    if (snapshot.get("slot") not in ("a", "b") or not generation.isascii() or not generation.isdecimal()
            or type(snapshot.get("switched_at")) is not int or snapshot["switched_at"] < 0):
        raise SystemExit("Cannot verify active release before writing")
    return snapshot["slot"] + ":" + generation


def get(url, timeout=45, attempts=4, delay=2):
    started = time.monotonic()
    deadline = started + 105
    local = url.startswith(ENDPOINT + "/api/")
    step = "snapshot" if local and "artifact?" in url else "pointer" if local else "pinned"
    for attempt in range(attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SystemExit(f"{step} GET budget exhausted")
        # Refresh only the nonce. Revision, slot and byte range stay fixed.
        target = url
        if attempt and local and "&v=" in url:
            target = url.rsplit("&v=", 1)[0] + "&v=" + str(time.time_ns())
        request = urllib.request.Request(target, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
        pause = delay * 2**attempt
        try:
            with urllib.request.urlopen(request, timeout=min(timeout, remaining)) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            status = error.code
            if local and status >= 500:
                print(f"{step} GET status={status} stage={edge_stage(error)} attempt={attempt+1}/{attempts}",
                      file=sys.stderr, flush=True)
            hint = (error.headers or {}).get("Retry-After")
            if status < 500 or status == 509:
                raise
            if hint:
                pause = retry_delay(hint, pause)
                if attempt + 1 == attempts:
                    raise SystemExit(f"{step} GET {status} Retry-After exceeds remaining attempts") from None
            if attempt + 1 == attempts:
                raise
        except (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, IncompleteRead) as error:
            status = type(error).__name__
            if attempt + 1 == attempts:
                raise
        now = time.monotonic()
        if pause >= deadline - now:
            raise SystemExit(f"{step} GET {status} retry exceeds budget")
        print(f"{step} GET {status} attempt={attempt+1}/{attempts} elapsed={now-started:.1f}s wait={pause:.1f}s",
              file=sys.stderr, flush=True)
        time.sleep(pause)
    raise RuntimeError("unreachable GET retry state")


def current_pointer():
    url = ENDPOINT + "/api/kv?key=" + KEY + "&v=" + str(time.time_ns())
    try:
        return json.loads(get(url, timeout=15).decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def immutable_identity(pointer):
    if not isinstance(pointer, dict):
        return None
    return {
        "schema_version": pointer.get("schema_version"),
        "source_repository": pointer.get("source_repository"),
        "assets_release_path": pointer.get("assets_release_path"),
        "release_id": pointer.get("release_id"),
        "artifacts": pointer.get("artifacts"),
    }


def verify_pointer_after_write(expected, attempts=10, delay=3):
    for attempt in range(attempts):
        try:
            actual = current_pointer()
        except urllib.error.HTTPError as error:
            if error.code < 500 or error.code == 509 or attempt + 1 == attempts:
                raise
        except (urllib.error.URLError, TimeoutError, socket.timeout):
            if attempt + 1 == attempts:
                raise
        else:
            if actual == expected:
                return actual
            if actual and dict(actual, snapshot={
                key: value for key, value in (actual.get("snapshot") or {}).items()
                if key != "switched_at"
            }) == expected:
                return actual
        if attempt + 1 < attempts:
            time.sleep(delay * (attempt + 1))
    raise SystemExit("Item release pointer readback mismatch after bounded verification")


def snapshot_url(commit, slot, start, count):
    return ENDPOINT + "/api/item-artifact?" + urllib.parse.urlencode(
        {"revision": commit, "slot": slot, "start": start, "count": count}
    )


def snapshot_file(commit, slot, file, attempts=1):
    url = snapshot_url(commit, slot, file["start"], file["count"])
    return get(url + "&v=" + str(time.time_ns()), attempts=attempts)


def verify_current_snapshot(previous, payloads):
    commit = previous.get("assets_revision")
    snapshot = previous.get("snapshot") or {}
    slot, files = snapshot.get("slot"), snapshot.get("files")
    if (not isinstance(commit, str) or len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit)
            or slot not in ("a", "b") or not isinstance(files, dict) or set(files) != set(payloads)):
        raise SystemExit("Active release snapshot metadata is incomplete")
    used_chunks = set()
    for name, raw in payloads.items():
        file = files[name]
        if not isinstance(file, dict):
            raise SystemExit("Active release snapshot entry is invalid: " + name)
        start, count = file.get("start"), file.get("count")
        if (type(start) is not int or type(count) is not int or not 0 <= start < SLOT_CHUNKS
                or not 1 <= count <= 16 or start + count > SLOT_CHUNKS or file.get("sha256") != sha(raw)):
            raise SystemExit("Active release snapshot entry is invalid: " + name)
        indexes = set(range(start, start + count))
        if indexes & used_chunks:
            raise SystemExit("Active release snapshot entries overlap: " + name)
        used_chunks.update(indexes)
    for name, raw in payloads.items():
        try:
            actual = snapshot_file(commit, slot, files[name], attempts=4)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise ActiveSnapshotDamage("Active release snapshot has a missing or wrong-revision shard: " + name) from None
            raise
        if actual != raw:
            raise ActiveSnapshotDamage("Active release snapshot bytes differ: " + name)
    if current_pointer() != previous:
        raise SystemExit("Active pointer changed during snapshot verification")


def current_snapshot_healthy(previous, payloads):
    try:
        verify_current_snapshot(previous, payloads)
        return True
    except ActiveSnapshotDamage:
        if current_pointer() != previous:
            raise SystemExit("Active pointer changed during snapshot verification") from None

    # The endpoint can observe transient propagation loss. Require a second
    # incompatible read and the same active pointer before rebuilding a slot.
    time.sleep(2)
    try:
        verify_current_snapshot(previous, payloads)
        return True
    except ActiveSnapshotDamage as error:
        if current_pointer() != previous:
            raise SystemExit("Active pointer changed during snapshot verification") from None
        print(f"{error}; rebuilding the complete release in the inactive slot.", flush=True)
        return False


def verify_published_snapshot(expected, payloads):
    active = verify_pointer_after_write(expected)
    try:
        verify_current_snapshot(active, payloads)
        return
    except ActiveSnapshotDamage:
        if current_pointer() != active:
            raise SystemExit("Active pointer changed during post-switch verification") from None

    time.sleep(11)
    try:
        verify_current_snapshot(active, payloads)
    except ActiveSnapshotDamage as error:
        raise SystemExit(f"Item active snapshot readback failed after pointer publication: {error}") from None


def plan_snapshot(previous, payloads, pointer):
    """Budget all fixed keys and the stored pointer before sending any shard."""
    active = (previous or {}).get("snapshot") or {}
    if previous is not None and (not isinstance(active, dict) or active.get("slot") not in ("a", "b")):
        raise SystemExit("Cannot identify the active slot")
    slot = "b" if active.get("slot") == "a" else "a"
    files = {}
    chunks = []
    for path, raw in payloads.items():
        parts = [raw[offset:offset + CHUNK_BYTES] for offset in range(0, len(raw), CHUNK_BYTES)]
        if not 1 <= len(parts) <= 16:
            raise SystemExit("Item snapshot file exceeds its supported size: " + path)
        files[path] = {"start": len(chunks), "count": len(parts), "sha256": sha(raw)}
        chunks.extend(parts)
    if len(chunks) > SLOT_CHUNKS:
        raise SystemExit("Item snapshot exceeds the fixed two-slot KV budget")
    layout = {"slot": slot, "files": files}
    # The Edge function adds a millisecond timestamp to the stored pointer.
    stored = dict(pointer, snapshot=dict(layout, switched_at=9999999999999))
    if len(json.dumps(stored, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 65536:
        raise SystemExit("Stored release pointer exceeds the 64 KiB bound")
    return layout, chunks


def publication_note(message):
    # Never include response bodies, URLs or request headers in summaries.
    print(message, flush=True)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        try:
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf8") as out:
                print("- " + message, file=out)
        except OSError:
            print("::warning::Publication summary unavailable")


def stage_snapshot(commit, previous, payloads, token, pointer):
    layout, chunks = plan_snapshot(previous, payloads, pointer)
    slot, files = layout["slot"], layout["files"]
    # Each fixed key holds a 40-byte Git revision, colon and base64 payload.
    encoded = sum(41 + 4 * ((len(chunk) + 2) // 3) for chunk in chunks)
    print(f"KV candidate slot={slot} shards={len(chunks)}/{SLOT_CHUNKS} shard_value_bytes={encoded}", flush=True)

    base = active_base(previous)
    # The artifact endpoint protects BOTH slots for 180 s after a switch.
    # A serial workflow lock does not imply that the protection has expired.
    if previous["snapshot"]["switched_at"] > 2**53 - 1:
        raise SystemExit("Invalid switch timestamp")
    switched = previous["snapshot"]["switched_at"] / 1000
    elapsed = time.time() - switched
    if elapsed < -3:
        raise SystemExit("Active switch time is in the future; refusing staging")

    def confirm_base():
        verify_remote_head(commit)
        if current_pointer() != previous:
            raise SystemExit("Active pointer changed during slot protection")
        if time.time() - switched < 180:
            raise SystemExit("Slot protection has not expired")

    if elapsed < 182:
        print(f"Waiting {182-elapsed:.1f}s for inactive slot protection", flush=True)
        time.sleep(182 - elapsed)
        confirm_base()
    conflict_checked = False
    last_write = {}
    writes = {}
    uncertain = []
    first_pass = time.perf_counter()
    recovery_wait = 0

    def wait_for_readback(seconds):
        nonlocal recovery_wait
        if seconds > 105 or recovery_wait + seconds > 300:
            raise SystemExit("KV write recovery budget exhausted; keep the active release")
        recovery_wait += seconds
        time.sleep(seconds)

    def stage_chunk(index, chunk):
        nonlocal conflict_checked
        url = snapshot_url(commit, slot, index, 1)

        def present(strict=False):
            try:
                actual = get(url + "&v=" + str(time.time_ns()), attempts=4)
                if strict and actual != chunk:
                    raise SystemExit("Conflicting candidate bytes after 409")
                return actual == chunk
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
                return False

        if present():
            return
        if index in last_write:
            # A repair pass may also see a stale replica after an acknowledged PUT.
            remaining = 65 - (time.monotonic() - last_write[index])
            if remaining > 0:
                wait_for_readback(remaining)
                if present():
                    return
            if current_pointer() != previous:
                raise SystemExit("Active pointer changed before shard repair")
        request = urllib.request.Request(url, data=base64.b64encode(chunk), method="POST",
            headers={"Authorization": "Bearer " + token, "Content-Type": "text/plain", "X-WFS-Base": base})
        for attempt in range(2):
            if writes.get(index, 0) >= 3:
                raise SystemExit("Per-shard write budget exhausted")
            writes[index] = writes.get(index, 0) + 1
            started = time.monotonic()
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    response.read()
                last_write[index] = time.monotonic()
                print(f"Shard acknowledged index={index} bytes={len(chunk)} write={writes[index]} "
                      f"elapsed={last_write[index]-started:.2f}s", flush=True)
                return
            except (urllib.error.URLError, TimeoutError, ConnectionError, IncompleteRead) as error:
                last_write[index] = time.monotonic()
                code = getattr(error, "code", None)
                uncertain.append(code)
                publication_note(f"Shard POST uncertain index={index} bytes={len(chunk)} "
                                 f"write={writes[index]} status={code} elapsed={last_write[index]-started:.2f}s")
                print(f"Chunk {index} POST status={code} stage={edge_stage(error)} "
                      f"elapsed={time.monotonic()-started:.1f}s attempt={attempt+1}/2", file=sys.stderr, flush=True)
                # Legacy base-read conflates cooldown and stale fences. Only
                # an explicit cooldown can be reconciled once per release.
                # The pointer POST is never replayed, even on a 409.
                if (code == 409 and edge_stage(error) == "slot-cooldown" and not attempt
                        and not conflict_checked and 180 <= time.time() - switched <= 245):
                    hint = (error.headers or {}).get("Retry-After", "")
                    if not hint.isascii() or not hint.isdecimal() or not 1 <= int(hint) <= 105:
                        raise
                    conflict_checked = True
                    if current_pointer() != previous:
                        raise SystemExit("Active pointer changed on shard conflict") from error
                    pause = max(65, int(hint))
                    wait_for_readback(pause)
                    confirm_base()
                    if present(strict=True):
                        print(f"Chunk {index} verified after 409; no replay", flush=True)
                        return
                    if current_pointer() != previous:
                        raise SystemExit("Active pointer changed before conflict retry")
                    print(f"Chunk {index} still absent after 409; one guarded retry", flush=True)
                    continue
                if code in REJECTED_WRITES or (code is not None and 400 <= code < 500):
                    raise
                pause = retry_delay((getattr(error, "headers", None) or {}).get("Retry-After"), 5)
                wait_for_readback(pause)
                if present():
                    return
                # Other EdgeOne nodes can still return the old value for 60s.
                if pause < 65:
                    wait_for_readback(65 - pause)
                    if present():
                        return
                if attempt or current_pointer() != previous:
                    raise SystemExit("KV chunk readback mismatch") from error

    for index, chunk in enumerate(chunks):
        stage_chunk(index, chunk)
    validation = time.perf_counter()
    for path, raw in payloads.items():
        file = files[path]
        for attempt in range(7):
            try:
                actual = snapshot_file(commit, slot, file, attempts=4)
                if len(actual) == len(raw) and sha(actual) == file["sha256"]:
                    break
            except urllib.error.HTTPError as error:
                # Exhausted transport retries do not prove missing bytes.
                if error.code != 404:
                    raise
            if attempt == 6:
                raise SystemExit("KV snapshot readback mismatch: " + path)
            time.sleep(11)
            if attempt in (2, 4):
                if current_pointer() != previous:
                    raise SystemExit("Active Item pointer changed during repair")
                for index in range(file["start"], file["start"] + file["count"]):
                    stage_chunk(index, chunks[index])
    # EdgeOne KV is eventually consistent. A successful immediate read can
    # precede a missing shard on a later read. Keep the old pointer throughout
    # the propagation window, then require another complete pass.
    for check in range(2):
        print(f"Verifying settled candidate slot={slot} pass={check + 1}", flush=True)
        time.sleep(65)
        if current_pointer() != previous:
            raise SystemExit("Active pointer changed during snapshot propagation")
        missing = []
        for path, raw in payloads.items():
            try:
                actual = snapshot_file(commit, slot, files[path], attempts=4)
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
                if check:
                    raise SystemExit("Missing settled KV candidate file: " + path) from None
                missing.append(path)
                continue
            if actual != raw:
                raise SystemExit("Bytes differ in settled KV candidate: " + path)
        if not missing:
            break
        for path in missing:
            if current_pointer() != previous:
                raise SystemExit("Active pointer changed before candidate repair")
            file = files[path]
            print(f"Rechecking individual chunks for missing candidate file: {path}", flush=True)
            for index in range(file["start"], file["start"] + file["count"]):
                stage_chunk(index, chunks[index])
    publication_note(f"Shard staging: parts={len(chunks)} writes={sum(writes.values())} "
                     f"extra_writes={sum(writes.values())-len(writes)} uncertain={len(uncertain)} "
                     f"http503={uncertain.count(503)} initial={validation-first_pass:.2f}s "
                     f"verification_and_repairs={time.perf_counter()-validation:.2f}s")
    if uncertain.count(503) >= 2:
        print("::warning::Repeated 503 during shard staging; verify transport health")
    return layout


def verify_remote_head(commit):
    try:
        remote = subprocess.check_output(
            ["git", "ls-remote", "--exit-code", "origin", "refs/heads/main"],
            cwd=ROOT, text=True, timeout=30, stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        raise SystemExit("Could not verify Assets remote main; refusing pointer publication") from None
    if remote != commit + "\trefs/heads/main":
        raise SystemExit("Candidate release is not the current remote main; refusing pointer publication")


def read_pinned_payloads(commit, release_raw=None):
    if not isinstance(commit, str) or len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
        raise SystemExit("Invalid assets commit SHA")

    raw_base = f"https://raw.githubusercontent.com/{REPOSITORY}/{commit}/"
    remote_release = get(raw_base + RELEASE_PATH)
    if release_raw is not None and remote_release != release_raw:
        raise SystemExit("Pinned raw item release differs from the pushed release")
    release = json.loads(remote_release.decode("utf-8"))
    try:
        validate_release_identity(release, read_json(ROOT / "item-artifact-contract.json"))
    except ValueError as error:
        raise SystemExit(str(error)) from None
    artifacts = release["artifacts"]

    payloads = {"item-release.json": remote_release}
    for name, artifact in sorted(artifacts.items()):
        path = artifact.get("path")
        expected_sha = artifact.get("sha256")
        expected_bytes = artifact.get("bytes")
        raw = get(raw_base + urllib.parse.quote(path, safe="/._-"))
        if len(raw) != expected_bytes or sha(raw) != expected_sha.lower():
            raise SystemExit("Pinned raw item artifact mismatch: " + path)
        payloads[path.removeprefix("data/item/")] = raw
    return release, payloads


def read_active_release():
    active = current_pointer()
    if not isinstance(active, dict):
        raise SystemExit("No active Item release pointer")
    generation = str(active.get("generation", ""))
    if not generation.isascii() or not generation.isdecimal():
        raise SystemExit("Active Item release generation is invalid")
    release, payloads = read_pinned_payloads(active.get("assets_revision"))
    if immutable_identity(active) != immutable_identity(release):
        raise SystemExit("Active Item pointer differs from its pinned Git release")
    return active, payloads


def main(argv=()):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-current", action="store_true",
                        help="Read the live pointer and all its public bytes against pinned Git, without writing.")
    args = parser.parse_args(argv)
    if args.verify_current:
        active, payloads = read_active_release()
        verify_current_snapshot(active, payloads)
        print(f"Public Item snapshot verified: commit={active['assets_revision']} "
              f"generation={active['generation']} slot={active['snapshot']['slot']} files={len(payloads)}")
        return

    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=10).strip()
    verify_remote_head(commit)
    release, payloads = read_pinned_payloads(commit, (ROOT / RELEASE_PATH).read_bytes())

    pointer = dict(release)
    pointer["assets_revision"] = commit
    previous = current_pointer()
    if (previous and previous.get("snapshot") and immutable_identity(previous) == immutable_identity(pointer)
            and current_snapshot_healthy(previous, payloads)):
        print(f"Active snapshot verified: commit={previous['assets_revision']} slot={previous['snapshot']['slot']} files={len(payloads)}")
        return

    token = os.environ.get("KV_WRITE_TOKEN", "")
    if not token:
        raise SystemExit("Missing KV_WRITE_TOKEN")
    generation = os.environ.get("GITHUB_RUN_ID", str(time.time_ns()))
    active_generation = str((previous or {}).get("generation", ""))
    if not generation.isascii() or not generation.isdecimal():
        raise SystemExit("Invalid Item release generation")
    if active_generation.isascii() and active_generation.isdecimal() and int(active_generation) > int(generation):
        raise SystemExit("Candidate generation is older than the active release")
    pointer["generation"] = generation
    stage_start = time.perf_counter()
    pointer["snapshot"] = stage_snapshot(commit, previous, payloads, token, pointer)
    activation_start = time.perf_counter()
    publication_note(f"Candidate verified: {len(payloads)} files, staging and verification "
                     f"{activation_start-stage_start:.1f}s. Activation pending.")
    verify_remote_head(commit)
    if current_pointer() != previous:
        raise SystemExit("Active Item pointer changed during staging; refusing publication")
    value = json.dumps(pointer, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(value.encode("utf-8")) > 65536:
        raise SystemExit("Item release pointer exceeds the 64 KiB bound")
    body = json.dumps({"key": KEY, "value": value}, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        ENDPOINT + "/api/update-kv",
        data=body,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                 "X-WFS-Base": active_base(previous)},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()
    except Exception as error:
        if isinstance(error, urllib.error.HTTPError) and error.code in REJECTED_WRITES:
            raise
        print(f"Pointer POST unconfirmed status={getattr(error, 'code', None)} stage={edge_stage(error)}; "
              "checking readback without replay", file=sys.stderr)
        hint = (getattr(error, "headers", None) or {}).get("Retry-After")
        if hint:
            pause = retry_delay(hint, 2)
            if pause > 105:
                raise SystemExit("Pointer POST retry delay exceeds budget; verify active slot before recovery")
            time.sleep(pause)
    verify_published_snapshot(pointer, payloads)
    publication_note(f"Active release verified: {commit}, activation and readback "
                     f"{time.perf_counter()-activation_start:.1f}s")
    print(f"ITEM RELEASE POINTER OK commit={commit} release_id={pointer['release_id']} files_checked={len(payloads)}")


if __name__ == "__main__":
    main(sys.argv[1:])

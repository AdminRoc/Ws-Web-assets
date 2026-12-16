#!/usr/bin/env python3
"""Build the v1 manifest using each artifact's explicit owner and canonical LF bytes."""
import argparse
import hashlib
import json
from pathlib import Path


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def release_bytes(path):
    """Use the bytes GitHub Actions commits, independent of Windows checkout EOLs."""
    return path.read_bytes().replace(b"\r\n", b"\n")


def release_identifier(release):
    """Identify the declared artifact bytes, not unrelated source-repository commits."""
    identity = {
        "schema_version": release["schema_version"],
        "source_repository": release["source_repository"],
        "assets_release_path": release["assets_release_path"],
        "artifacts": release["artifacts"],
    }
    payload = json.dumps(
        identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    # The browser contract currently accepts a 40-hex release id. Keep that shape
    # while deriving it from the SHA-256 digest of the complete artifact manifest.
    return hashlib.sha256(payload).hexdigest()[:40]


def validate_release_identity(release, contract):
    """Require the complete declared mapping before following any remote path."""
    if (not isinstance(release, dict) or type(release.get("schema_version")) is not int
            or release["schema_version"] != 1
            or release.get("source_repository") != contract["source_repository"]
            or release.get("assets_release_path") != "data/item/item-release.json"):
        raise ValueError("Item release contract header mismatch")
    artifacts = release.get("artifacts")
    declared = contract["artifacts"]
    if (not declared or not isinstance(artifacts, dict) or len(artifacts) != len(declared)
            or set(artifacts) != {item["id"] for item in declared}):
        raise ValueError("Item release contract key set mismatch")
    paths = set()
    for item in declared:
        name = item["id"]
        entry = artifacts[name]
        path = item["asset_path"]
        if (not isinstance(entry, dict) or entry.get("path") != path or path in paths
                or entry.get("delivery") != item["delivery"] or entry.get("kv_key") != item.get("kv_key")
                or type(entry.get("bytes")) is not int or entry["bytes"] <= 0
                or not isinstance(entry.get("sha256"), str) or len(entry["sha256"]) != 64
                or any(ch not in "0123456789abcdef" for ch in entry["sha256"])):
            raise ValueError("Item release contract entry mismatch: " + name)
        paths.add(path)
    if release.get("release_id") != release_identifier(release):
        raise ValueError("Item release identity mismatch")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", required=True, help="Legacy source root. Production uses explicit Assets owners.")
    parser.add_argument("--assets-root", default=".", help="Local Ws-Web-assets root")
    parser.add_argument("--contract", default="item-artifact-contract.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    source_root = Path(args.source_root).resolve()
    assets_root = Path(args.assets_root).resolve()
    contract = read_json(assets_root / args.contract)
    release = {
        "schema_version": 1,
        "source_repository": contract["source_repository"],
        "assets_release_path": "data/item/item-release.json",
        "artifacts": {},
    }
    changed = []

    for artifact in contract["artifacts"]:
        owner = artifact.get("source_repository", contract["source_repository"])
        origin_root = assets_root if owner == contract["asset_repository"] else source_root
        source = origin_root / artifact["source_path"]
        target = assets_root / artifact["asset_path"]
        if not source.is_file():
            raise SystemExit(f"missing required source: {source}")
        payload = release_bytes(source)
        json.loads(payload.decode("utf-8"))
        digest = hashlib.sha256(payload).hexdigest()
        if artifact["delivery"] in ("kv-and-assets", "assets-only", "raw-only"):
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.is_file() or release_bytes(target) != payload:
                changed.append(str(target.relative_to(assets_root)))
                if not args.dry_run:
                    target.write_bytes(payload)
        release["artifacts"][artifact["id"]] = {
            "path": artifact["asset_path"],
            "sha256": digest,
            "bytes": len(payload),
            "delivery": artifact["delivery"],
            "kv_key": artifact.get("kv_key"),
        }

    release["release_id"] = release_identifier(release)
    validate_release_identity(release, contract)
    release_path = assets_root / "data/item/item-release.json"
    release_text = (json.dumps(release, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if not release_path.is_file() or release_bytes(release_path) != release_text:
        changed.append(str(release_path.relative_to(assets_root)))
        if not args.dry_run:
            release_path.parent.mkdir(parents=True, exist_ok=True)
            release_path.write_bytes(release_text)

    print(json.dumps({"dry_run": args.dry_run, "release_id": release["release_id"], "changed": changed}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

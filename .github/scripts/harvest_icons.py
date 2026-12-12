#!/usr/bin/env python3
"""Audit the committed icon catalog, or register a locally reviewed set of images.

The .github/scripts/reviewed-icons.json review file maps each exact English item name to {"path": "icons/...",
"sha256": "..."}. A review can explicitly reuse another item's image. This
entry point never guesses associations from a search result or a filename.
"""
import argparse
import hashlib
import io
import json
import os
import re
import tempfile
from pathlib import Path

FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}


def unique_mapping(pairs):
    result = {}
    for key, value in pairs:
        if not key.strip() or key in result:
            raise ValueError(f"Empty or duplicate icon key: {key!r}")
        result[key] = value
    return result


def read_mapping(raw):
    value = json.loads(raw, object_pairs_hook=unique_mapping)
    if not isinstance(value, dict):
        raise ValueError("Expected a mapping")
    return value


def file_index(root):
    folder = root / "icons"
    if folder.is_symlink() or folder.resolve().parent != root.resolve():
        raise ValueError("Invalid icons directory")
    names = {}
    for file in folder.iterdir():
        key = file.name.casefold()
        if key in names:
            raise ValueError(f"Case collision in icons: {file.name}")
        names[key] = file.name
    return names


def checked_file(root, relative, names):
    if not isinstance(relative, str) or not re.fullmatch(r"icons/[A-Za-z0-9_.-]+", relative):
        raise ValueError(f"Invalid icon path: {relative!r}")
    file = root / relative
    if names.get(file.name.casefold()) != file.name or file.is_symlink() or not file.is_file():
        raise ValueError(f"Missing, linked or incorrectly cased icon: {relative}")
    if not file.stat().st_size:
        raise ValueError(f"Empty icon: {relative}")
    return file


def decoded_format(raw):
    from PIL import Image

    with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP"]) as image:
        image.verify()
    with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP"]) as image:
        image.load()
        return image.format


def validate_reviews(root, manifest, approvals, eligible, names):
    additions = {}
    for name, review in approvals.items():
        if not isinstance(review, dict) or set(review) != {"path", "sha256"}:
            raise ValueError(f"Incomplete icon review: {name}")
        relative = review["path"]
        if name not in eligible or (name in manifest and manifest[name] != relative):
            raise ValueError(f"Unknown name or conflicting icon mapping: {name}")
        file = checked_file(root, relative, names)
        raw = file.read_bytes()
        if hashlib.sha256(raw).hexdigest() != review["sha256"]:
            raise ValueError(f"Reviewed image has changed: {name}")
        if decoded_format(raw) != FORMATS.get(file.suffix.lower()):
            raise ValueError(f"Image format disagrees with its extension: {name}")
        if name not in manifest:
            additions[name] = relative
    return additions


def apply_review(root, approvals, eligible):
    target = root / "manifest.json"
    original = target.read_bytes()
    manifest = read_mapping(original)
    if not manifest:
        raise ValueError("Existing icon manifest is empty")
    names = file_index(root)
    for relative in set(manifest.values()):
        checked_file(root, relative, names)

    additions = validate_reviews(root, manifest, approvals, eligible, names)
    if not additions:
        return 0
    manifest.update(additions)
    payload = json.dumps(manifest, ensure_ascii=False, indent=0, separators=(",", ":")).encode()
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as handle:
        pending = Path(handle.name)
    try:
        pending.write_bytes(payload)
        if target.read_bytes() != original:
            raise ValueError("Icon manifest changed during review")
        for review in approvals.values():
            file = checked_file(root, review["path"], names)
            if hashlib.sha256(file.read_bytes()).hexdigest() != review["sha256"]:
                raise ValueError("Reviewed image changed before publication")
        os.replace(pending, target)
    finally:
        pending.unlink(missing_ok=True)
    return len(additions)


# Preserve the pre-review catalog, including historical filenames with legacy
# extensions. Hash decoded JSON so line endings and key order are immaterial.
# Assets b529604, cross-checked against every Git blob on 2026-12-12.
LEGACY_ICONS = "80b383064dd54bf40ef57d13501f139588f829988ed9ffa7193ac2cc4f46dcec"
LEGACY_WIKI = "e16dae67111502e1da208ac4a8bb1e208b30564f7f21280040ec24363ce42ae5"


def identity(mapping):
    raw = json.dumps(mapping, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def icon_identity(root, mapping):
    names = file_index(root)
    entries = {}
    for name, relative in mapping.items():
        raw = checked_file(root, relative, names).read_bytes()
        entries[name] = [relative, hashlib.sha256(raw).hexdigest()]
    return identity(entries)


def verify_wiki(path):
    if identity(read_mapping(path.read_bytes())) != LEGACY_WIKI:
        raise ValueError("Wiki thumbnail mappings differ from the preserved catalog. Review required.")


def verify_release(root, approvals, baseline=LEGACY_ICONS):
    manifest = read_mapping((root / "manifest.json").read_bytes())
    legacy = {key: path for key, path in manifest.items() if key not in approvals}
    if icon_identity(root, legacy) != baseline:
        raise ValueError("Icon baseline differs. Check for unreviewed additions, changes or missing images.")
    for name, review in approvals.items():
        if name not in manifest or not isinstance(review, dict) or manifest[name] != review.get("path"):
            raise ValueError(f"Manifest does not contain the reviewed path: {name}")
    # Recheck approved content independently of the catalog's current tradability.
    # The check path must never write, even if the manifest changes underfoot.
    validate_reviews(root, manifest, approvals, set(approvals), file_index(root))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Register manually reviewed local files")
    parser.add_argument("--wiki-index", type=Path, default=Path("data/item/wiki-icon-harvest.json"))
    args = parser.parse_args()
    root = Path.cwd()
    verify_wiki(args.wiki_index)
    review_path = root / ".github/scripts/reviewed-icons.json"
    reviews = read_mapping(review_path.read_bytes()) if review_path.exists() else {}
    if args.apply:
        catalog = json.loads((root / "data/item/wm-items.json").read_bytes())["items"]
        drops = json.loads((root / "data/item/drops-index.json").read_bytes())["items"]
        if not isinstance(catalog, list) or not catalog or not isinstance(drops, dict) or not drops:
            raise ValueError("Invalid market or drops input")
        existing = read_mapping((root / "manifest.json").read_bytes())
        verify_release(root, {k: v for k, v in reviews.items() if k in existing})
        eligible = {row["en"] for row in catalog} | set(drops) | set(existing)
        added = apply_review(root, reviews, eligible)
        print(f"Reviewed additions: {added}")
    verify_release(root, reviews)
    print(f"Icon audit passed. Reviewed entries since baseline: {len(reviews)}")


if __name__ == "__main__":
    main()

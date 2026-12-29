"""Compare displayable titles with the reviewed catalog. Never publish raw input."""
import argparse
import json
import os
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

import glyph_issues as issues
from glyph_watch import unique_fields

KNOWN = Path(__file__).with_name("title-known.txt")
MARK = "<!-- ws-title-v1 "
TITLE = "[称号更新]"
TEST = "[通知测试] 称号提醒通道"
LIMIT = 4 * 1024 * 1024


def baseline():
    ids = KNOWN.read_text(encoding="utf8").splitlines()
    if len(ids) < 236 or ids != sorted(set(ids)) or not all(valid_id(x) for x in ids):
        raise ValueError("Invalid title baseline")
    return set(ids)


def valid_id(key):
    return isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_]{1,100}", key)


def validate(found):
    if not isinstance(found, dict) or len(found) > 100:
        raise ValueError("Unexpected number of candidates")
    for key, text in found.items():
        if (not valid_id(key) or not isinstance(text, str) or not text.strip()
                or len(text) > 180 or not text.isprintable()
                or any(token in text for token in ('@', '`', '<', '>', '/', '\\', ':'))):
            raise ValueError("Invalid title candidate")
    return found


def compare(rows, known):
    if not isinstance(rows, list):
        raise ValueError("Invalid catalog")
    seen, titles = set(), {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("uniqueName"), str):
            raise ValueError("Missing identifier")
        key = row["uniqueName"].rsplit("/", 1)[-1]
        if not valid_id(key) or key in seen:
            raise ValueError("Invalid or duplicate identifier")
        seen.add(key)
        text = row.get("title")
        if text is None or text == "":
            continue
        if not isinstance(text, str):
            raise ValueError("Invalid title")
        titles[key] = text.replace("<NAME>", "…").strip()
    if not known or not known.issubset(titles):
        raise ValueError("Previously reviewed titles missing. Inspect the catalog manually.")
    return validate({key: titles[key] for key in sorted(titles.keys() - known)})


def collect():
    url = os.environ.get("TITLE_CATALOG_URL", "")
    if not url:
        raise SystemExit("Configure TITLE_CATALOG_URL before enabling the daily check.")
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
            raise ValueError
        request = Request(url, headers={"User-Agent": "wfspeed-assets/1.0"})
        for attempt in range(3):
            try:
                with build_opener(issues.NoRedirect).open(request, timeout=25) as response:
                    raw = response.read(LIMIT + 1)
                break
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)
        if len(raw) > LIMIT:
            raise ValueError
        rows = json.loads(raw, object_pairs_hook=unique_fields)
    except Exception:
        raise SystemExit("Unable to read the title catalog.") from None
    return compare(rows, baseline())


def publish(found):
    known = baseline()
    pending = {issues.fingerprint(key): key for key in validate(found) if key not in known}
    if not pending:
        return
    issues.remove_reported(pending, TITLE, MARK)
    if not pending:
        return
    lines = ["请核对以下称号的中文名、显示位置和获取条件。确认收录后同步更新称号清单。", ""]
    for key in sorted(pending.values()):
        lines.append(f"- `{found[key]}` · `{key}`")
    body = "\n".join(lines + ["", issues.marker(pending, MARK)])
    if len(body.encode()) > 65000:
        raise ValueError("Digest too large")
    issues.create(f"{TITLE} 发现 {len(pending)} 条新称号候选", body, set(pending), MARK)


def test_channel():
    keys = {issues.fingerprint("title-notification-channel-test")}
    existing = [row for row in issues.history() if row["title"] == TEST]
    if existing:
        issues.confirm(existing[0]["number"], keys, MARK)
    else:
        issues.create(TEST, "仅验证称号提醒的 GitHub 通知、指派和重复运行去重。没有新增称号，无需收录。\n\n"
                      + issues.marker(keys, MARK), keys, MARK)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--report", type=Path)
    mode.add_argument("--notify", type=Path)
    mode.add_argument("--test-channel", action="store_true")
    args = parser.parse_args()
    if args.notify or args.test_channel:
        if (os.environ.get("GITHUB_REPOSITORY") != "AdminRoc/Ws-Web-assets"
                or os.environ.get("GITHUB_REF") != "refs/heads/main"):
            raise SystemExit("Only the official main branch may notify")
        if args.test_channel:
            test_channel()
        else:
            publish(json.loads(args.notify.read_text(encoding="utf8"), object_pairs_hook=unique_fields))
    else:
        found = collect()
        print(f"Reviewed: {len(baseline())}. New candidates: {len(found)}.")
        if args.report:
            args.report.write_text(json.dumps(found), encoding="utf8")

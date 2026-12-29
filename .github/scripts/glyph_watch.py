"""Read browse.wf glyph definitions and send a single opt-in review digest."""
import argparse
from email.message import EmailMessage
import json
import os
from pathlib import Path
import re
import smtplib
import ssl
import time
from urllib.request import Request, urlopen

PAGE = "https://browse.wf/glyphs"
FEED = "https://browse.wf/warframe-public-export-plus/ExportFlavour.json"
REPO = "calamity-inc/warframe-public-export-plus"
BASE = "/Lotus/Types/Items/AvatarImageItem"
ROOT = "/Lotus/Types/StoreItems/AvatarImages/"
SYMBOL = "/Lotus/Interface/Icons/Player/LotusSymbol.png"
KNOWN = Path(__file__).with_name("glyph-known.txt")
MINIMUM = 1725
LIMIT = 32 * 1024 * 1024


def fetch(url):
    for attempt in range(3):
        try:
            req = Request(url, headers={"User-Agent": "wfspeed-assets/1.0 (non-commercial glyph watch)"})
            with urlopen(req, timeout=25) as response:
                data = response.read(LIMIT + 1)
            if len(data) > LIMIT:
                raise ValueError("Oversized response")
            return data.decode("utf-8-sig")
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def valid(value):
    if not isinstance(value, str) or not value or len(value) > 512 or not value.isprintable():
        raise ValueError("Invalid glyph field")
    return value


def paths(rows):
    result = set()
    for row in rows:
        if not valid(row).startswith(ROOT) or row == ROOT or row in result:
            raise ValueError("Invalid or duplicate glyph path")
        result.add(row)
    return result


def baseline(file=KNOWN):
    known = paths(ROOT + row for row in file.read_text(encoding="utf8").splitlines())
    if len(known) < MINIMUM:
        raise ValueError("Incomplete baseline")
    return known


def sync(registry, file=KNOWN):
    source = json.loads(registry.read_text(encoding="utf8"))
    entries = source["entries"]
    ids = {row["id"] for row in entries}
    if (ids != set(range(1, len(entries) + 1)) or source["nextId"] != len(entries) + 1
            or not set(source["aliases"].values()) <= ids):
        raise ValueError("Check Item registry first")
    known = paths([row["path"] for row in entries] + list(source["aliases"]) + list(source["excluded"]))
    if len(known) < MINIMUM or (file.exists() and not baseline(file) <= known):
        raise ValueError("Refusing to drop previously reviewed paths")
    file.write_text("".join(p[len(ROOT):] + "\n" for p in sorted(known)), encoding="utf8", newline="\n")
    print(f"Reviewed paths: {len(known)}")


def exclusions(html):
    # Read the page's literal list only. Never execute downloaded JavaScript.
    match = re.search(r'const\s+exclude\s*=\s*\{([^{}]*)\}', html)
    if not match or not all(x in html for x in (FEED, BASE, SYMBOL, "item.icon in exclude")):
        raise ValueError("Review browse.wf glyph selection rules")
    items = json.loads("{" + match[1].rstrip().removesuffix(",") + "}", object_pairs_hook=unique_fields)
    if not items or not all(k.startswith("/") and v is True for k, v in items.items()):
        raise ValueError("Invalid exclusion list")
    return set(items)


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate export field or path")
    return fields


def definitions(raw):
    data = json.loads(raw, object_pairs_hook=unique_fields)
    rows = {}
    for name, item in data.items():
        if item.get("base") == BASE:
            valid(item["name"])
            valid(item["icon"])
            rows[name] = item
    paths(rows)
    return rows


def detect(known, page, upstream, excluded):
    if len(page.keys() & known) < 1600 or len(upstream.keys() & known) < 1700:
        raise ValueError("Unexpected source coverage, check for a partial feed or schema change")
    found = {}
    for path, row in (page | upstream).items():
        if path in known or row["icon"] in excluded or row["icon"] == SYMBOL:
            continue
        origin = "双方" if path in page and path in upstream else ("页面" if path in page else "上游")
        found[path] = dict(icon=row["icon"], key=row["name"], origin=origin)
    if len(found) > 100:
        raise ValueError("Over 100 candidates. Inspect the baseline and source before notifying.")
    return found


def scan():
    excluded = exclusions(fetch(PAGE))
    page = definitions(fetch(FEED))
    revision = json.loads(fetch(f"https://api.github.com/repos/{REPO}/commits/HEAD"))["sha"]
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Missing export revision")
    raw = f"https://raw.githubusercontent.com/{REPO}/{revision}/"
    upstream = definitions(fetch(raw + "ExportFlavour.json"))
    known = baseline()
    shared = page.keys() & upstream.keys()
    conflicts = sorted(path for path in shared if page[path] != upstream[path])
    print(f"Shared paths: {len(shared)}, identical definitions: {len(shared)-len(conflicts)}")
    for path in conflicts[:20]:
        fields = [key for key in ("name", "icon", "base") if page[path].get(key) != upstream[path].get(key)]
        print("Definition mismatch:", json.dumps(path), fields or ["metadata"])
    found = detect(known, page, upstream, excluded)
    print(f"browse.wf {len(page)} | export {len(upstream)} @ {revision} | reviewed {len(known)} | candidates {len(found)}")
    if found:
        try:
            labels = json.loads(fetch(raw + "dict.zh.json"))
            for row in found.values():
                row["label"] = valid(labels.get(row["key"]) or row["key"])
        except (ValueError, OSError, AttributeError):
            print("Chinese labels unavailable. Using localization keys.")
    return {"revision": revision, "found": found}


def digest(report, pending):
    lines = [f"发现 {len(pending)} 条新浮印候选，请核对后手动录入 Item。", PAGE,
             f"https://github.com/{REPO}/tree/{report['revision']}",
             "上游候选可能尚未出现在页面缓存中。同图、改名和替换请先人工核实。"]
    for path in sorted(pending):
        row = report["found"][path]
        origin = "两源均收录此路径" if row["origin"] == "双方" else row["origin"]
        lines.extend(["", f"【{origin}】{row.get('label', row['key'])}", path, row["icon"]])
    lines.extend(["", "录入步骤见 Item 的 docs/item-glyphs-g2.md。处理后请同步 Assets 检测基线。"])
    return "\n".join(lines)


def send(subject, body):
    host, port, user, password, sender, recipient = (
        os.getenv("GLYPH_" + key) for key in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "FROM", "TO"))
    if not all((host, user, password, sender, recipient)):
        raise ValueError("Missing glyph mail secrets")
    port = int(port or 465)
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = sender
    message["To"] = recipient
    message.set_content(body)
    context = ssl.create_default_context()
    try:
        if port == 465:
            client = smtplib.SMTP_SSL(host, port, timeout=30, context=context)
        else:
            client = smtplib.SMTP(host, port, timeout=30)
        with client:
            if port != 465:
                client.starttls(context=context)
            client.login(user, password)
            if client.send_message(message):
                raise RuntimeError("Some recipients refused")
    except Exception:
        raise RuntimeError("Glyph SMTP delivery failed. Check TLS, account and recipients.") from None


def notify(report, receipt):
    sent = paths(receipt.read_text(encoding="utf8").splitlines()) if receipt.exists() else set()
    pending = paths(report["found"]) - sent
    if pending:
        send(f"[Warframe Speed] {len(pending)} 条新增浮印待核对", digest(report, pending))
        receipt.write_text("".join(p + "\n" for p in sorted(sent | pending)), encoding="utf8")
    print(f"Newly notified: {len(pending)}")
    return bool(pending)


def main():
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sync", type=Path, metavar="ITEM_REGISTRY")
    mode.add_argument("--report", type=Path)
    mode.add_argument("--notify", type=Path, metavar="REPORT")
    args = parser.parse_args()
    if args.sync:
        sync(args.sync)
    elif args.notify:
        report = json.loads(args.notify.read_text(encoding="utf8"))
        if not report["found"] and not all(os.getenv("GLYPH_" + key) for key in
                                           ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "FROM", "TO")):
            print("::warning::Glyph mail secrets incomplete. Future candidates cannot be mailed.")
        sent = notify(report, Path(".glyph-notified"))
        if sent and os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf8") as output:
                print("sent=true", file=output)
    else:
        report = scan()
        if args.report:
            args.report.write_text(json.dumps(report), encoding="utf8")
        elif report["found"]:
            # Never let source text begin a runner command in a preview.
            for line in digest(report, report["found"]).splitlines():
                print("| " + line)


if __name__ == "__main__":
    main()

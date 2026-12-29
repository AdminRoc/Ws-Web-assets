"""Publish one public review digest, with closed issues retained as receipts."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from glyph_watch import PAGE, REPO, baseline, fetch, paths, unique_fields, valid

OWNER = "AdminRoc"
BOT = "github-actions[bot]"
TITLE = "[浮印更新]"
TEST = "[通知测试] 浮印提醒通道"
API = "https://api.github.com/repos/AdminRoc/Ws-Web-assets/issues"
MARK = "<!-- ws-glyph-v1 "


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def api(route, data=None):
    req = Request(API + route, data=None if data is None else json.dumps(data).encode(),
                  headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                           "Accept": "application/vnd.github+json", "Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with build_opener(NoRedirect).open(req, timeout=20) as response:
                return json.load(response), 'rel="next"' in response.headers.get("Link", "")
        except OSError as exc:
            # POST may already have succeeded. Resolve through issue history, never retry blindly.
            if data is not None or attempt == 2 or (isinstance(exc, HTTPError) and exc.code < 500):
                raise
            time.sleep(2 ** attempt)


def fingerprint(value):
    return hashlib.sha256(value.encode("utf8")).hexdigest()


def marker(keys, prefix=MARK):
    payload = " ".join(sorted(keys))
    return prefix + fingerprint(payload) + " " + payload + " -->"


def receipt(body, prefix=MARK):
    line = next((s for s in body.splitlines() if s.startswith(prefix)), "")
    keys = line.split()[3:-1]
    if (not 1 <= len(keys) <= 100 or any(not re.fullmatch("[a-f0-9]{64}", k) for k in keys)
            or len(set(keys)) != len(keys) or line != marker(keys, prefix) or body.count(prefix) != 1):
        raise ValueError("Damaged notification receipt. Restore the original marker before continuing.")
    return set(keys)


def history():
    seen = set()
    for page in range(1, 101):
        rows, more = api(f"?state=all&sort=created&direction=asc&per_page=100&page={page}")
        if not isinstance(rows, list) or (more and len(rows) != 100):
            raise ValueError("Incomplete issue history")
        for row in rows:
            number = row["number"]
            if number in seen:
                raise ValueError("Unstable pagination")
            seen.add(number)
            if "pull_request" not in row and row["user"]["login"] == BOT:
                yield row
        if not more and len(rows) < 100:
            return
    raise ValueError("Issue history exceeds safety bound")


def assigned(issue):
    return any(user["login"].casefold() == OWNER.casefold() for user in issue["assignees"])


def confirm(number, expected, prefix=MARK):
    route = f"/{int(number)}"
    row, _ = api(route)
    identity_ok = receipt(row["body"], prefix) == expected if expected else row["title"] == TEST
    if row["user"]["login"] != BOT or not identity_ok:
        raise ValueError("Unexpected notification identity")
    if not assigned(row):
        api(route + "/assignees", {"assignees": [OWNER]})
        row, _ = api(route)
        if not assigned(row):
            raise RuntimeError(f"Assignment not confirmed for issue #{number}")
    print(f"Verified issue #{number} and assignment")


def create(title, body, keys, prefix=MARK):
    row, _ = api("", {"title": title, "body": body, "assignees": [OWNER]})
    confirm(row["number"], keys, prefix)


def literal(value):
    return valid(value).replace(chr(96), "ˋ").replace("@", "＠").replace("<", "＜").replace(">", "＞")


def image_index(revision):
    try:
        raw = fetch(f"https://raw.githubusercontent.com/{REPO}/{revision}/ExportImages.json")
        index = json.loads(raw, object_pairs_hook=unique_fields)
        if isinstance(index, dict):
            return index
    except (OSError, ValueError):
        pass
    print("Image index unavailable. Sending text only.")
    return {}


def image_link(icon, images):
    meta = images.get(icon)
    if not isinstance(meta, dict):
        return None
    name = str(meta.get("forumName") or "")
    version = str(meta.get("contentHash") or "")
    if re.fullmatch("[a-zA-Z0-9_-]+", name):
        return f"https://media.invisioncic.com/Mwarframe/pages_media/{name}.png"
    if re.fullmatch(r"/Lotus/[\w/.-]+", icon) and ".." not in icon and re.fullmatch("[a-zA-Z0-9_-]+", version):
        return f"https://content.warframe.com/PublicExport{icon}!{version}"
    return None


def remove_reported(pending, title=TITLE, prefix=MARK):
    repairs = []
    for row in history():
        body = row["body"] or ""
        if not row["title"].startswith(title) and prefix not in body:
            continue
        keys = receipt(body, prefix)
        if keys.intersection(pending) and row["state"] == "open" and not assigned(row):
            repairs.append((row["number"], keys))
        for key in keys:
            pending.pop(key, None)
    for number, keys in repairs:
        confirm(number, keys, prefix)


def publish(report):
    revision = report["revision"]
    found = report["found"]
    if not re.fullmatch("[a-f0-9]{40}", revision) or not isinstance(found, dict) or len(found) > 100:
        raise ValueError("Invalid glyph report")
    pending = {fingerprint(path): path for path in paths(found) - baseline()}
    if not pending:
        print("No candidates. No notification needed.")
        return
    remove_reported(pending)
    if not pending:
        print("All candidates already reported.")
        return
    lines = [f"发现 {len(pending)} 条未收录的浮印路径。新路径也可能是已有浮印的别名或替换，请核对图案。",
             "", f"[查看浮印目录]({PAGE}) · [查看导出版本](https://github.com/{REPO}/tree/{revision})",
             "", "来源仅为上游时，页面可能尚未更新。", ""]
    images = image_index(revision)
    for path in sorted(pending.values()):
        item = found[path]
        link = image_link(item["icon"], images)
        if link:
            lines.append(f'<a href="{link}"><img src="{link}" width="80" alt="浮印"></a>\n')
        if item["origin"] not in ("页面", "上游", "双方"):
            raise ValueError("Invalid glyph origin")
        origin = "两源均收录此路径" if item["origin"] == "双方" else item["origin"]
        lines.extend([f"**{origin}** · " + chr(96) + literal(item.get("label") or item["key"]) + chr(96),
                      "", "    " + literal(path), "    " + literal(item["icon"]), ""])
    body = "\n".join(lines + [marker(pending)])
    if len(body.encode()) > 65000:
        body = "\n".join([line for line in lines if not line.startswith("<a ")] + [marker(pending)])
    if len(body.encode()) > 65000:
        raise ValueError("Digest too large. Review candidates before notifying.")
    create(f"{TITLE} 发现 {len(pending)} 条新浮印候选", body, set(pending))


def test_channel():
    existing = [row for row in history() if row["title"] == TEST]
    if existing:
        confirm(existing[0]["number"], set())
    else:
        create(TEST, "仅验证 GitHub 通知与指派。没有新增浮印，无需收录。", set())


if __name__ == "__main__":
    if os.environ.get("GITHUB_REPOSITORY") != "AdminRoc/Ws-Web-assets" or os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise SystemExit("Only the official main branch may notify")
    if sys.argv[1:] == ["--test-channel"]:
        test_channel()
    else:
        publish(json.loads(Path(sys.argv[1]).read_text(encoding="utf8"), object_pairs_hook=unique_fields))

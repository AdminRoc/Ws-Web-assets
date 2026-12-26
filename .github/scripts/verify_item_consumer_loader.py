"""Check the deployed Item entrypoints before publishing a data pointer."""

import os
import re
import time
import sys
from pathlib import Path
from hashlib import sha256
from html.parser import HTMLParser
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from github_read import retry_after_seconds


LOADER_PATH = "/js/item-release-loader.js"
WORKSPACE_PATH = "/js/item-workspace.js"
BOOTSTRAP_ASSIGNMENT = re.compile(r"(?m)^\s*script\.src\s*=\s*(['\"])([^'\"]+)\1;")
RELEASE_GUARDS = ("release artifact hash mismatch", "verified release hash unavailable", "item_release_meta")
PER_ARTIFACT_KV = re.compile(r"IT_CDN\s*\+\s*encodeURIComponent\(\s*artifact\.(?:key|kv_key)")
JAVASCRIPT_TYPES = {"application/javascript", "text/javascript", "application/x-javascript"}


# Review only the data reader and its installer, never pin the site, styles or
# unrelated UI. Source: Ws-Web-item 0f57a82, scripts/sync-item-shell.mjs.
# Add a pair before changing the loader contract, exercise ITEM_CHECKOUT and
# keep the previous pair during deployment. No execution of network JavaScript.
REVIEWED_INLINE = {
    # Item 1503d9f: bounded gzip on the snapshot route only. The release
    # length and SHA still cover the decoded bytes. Installer unchanged.
    ("77b56d03181bdd17bcd35ad69e20db064b10ac42a08463a8e849aa04ef0ac529",
     "a1ca1c17be8298fd40262bb7b898048353983a14e2550916f518a149438a4e4e"),
    # Item 06a5e07: the existing snapshot timeout and markup guard, paired
    # with the 20261221-read-health installer. Keep the previous pair for rollout.
    ("f7da3619e620e30688d4eec230644f13ce6cdc6527e0c99b019829ac0c9097b6",
     "a1ca1c17be8298fd40262bb7b898048353983a14e2550916f518a149438a4e4e"),
    ("8467c1f9910c63a8ba85d510a5357686ae4b255d1c95e939811a52c22998faaa",
     "1ee9393dcd2a01645cbea786b353e1c61116f7cfd7ab45fbce6eb024ce7a8355"),
}
FACTORY = re.compile(r"window\.installItemReleaseLoader = function \(\) \{\n(.+)\n\};", re.S)
INSTALLER = re.compile(r"^  function loadArtifactLoader\(\) \{.*?^  \}$", re.M | re.S)
EXPORT = re.compile(r"window\.ITWorkspace\s*=\s*\{[^{}]*\bloadArtifactLoader\s*[,}]", re.S)
CALL = re.compile(r"(?m)^\s*(?:const loader = |return )window\.ITWorkspace\.loadArtifactLoader\(\)")
RESERVED = re.compile(r"installItemReleaseLoader|(?:window|root)\.itFetch\s*=[^=]|/js/item-release-loader\.js")


def digest(source):
    return sha256(source.strip().encode("utf-8")).hexdigest()


class ScriptSources(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sources = []
        self.embedded = []
        self.other = []
        self.inert = 0
        self.script = None

    def handle_starttag(self, tag, attributes):
        if tag in ("template", "noscript", "textarea", "title"):
            self.inert += 1
        if self.inert or tag != "script":
            return
        attrs = dict(attributes)
        src = attrs.get("data-item-source")
        kind = (attrs.get("type") or "").strip().lower()
        if len(attrs) != len(attributes) and ("src" in attrs or src):
            raise ValueError("Ambiguous Item script attributes")
        if src in (LOADER_PATH, WORKSPACE_PATH):
            if "src" in attrs or "nomodule" in attrs or kind not in ("", "text/javascript", "application/javascript"):
                raise ValueError("Invalid embedded Item script")
        elif "nomodule" in attrs or kind not in ("", "text/javascript", "application/javascript", "module"):
            return
        elif "src" in attrs:
            if attrs["src"]:
                self.sources.append(attrs["src"])
            return
        self.script = (src, [])

    def handle_data(self, data):
        if self.script is not None:
            self.script[1].append(data)

    def handle_endtag(self, tag):
        if tag in ("template", "noscript", "textarea", "title"):
            self.inert = max(0, self.inert - 1)
        if tag != "script" or self.script is None:
            return
        src, parts = self.script
        self.script = None
        source = "".join(parts).replace("\r\n", "\n").strip()
        if src in (LOADER_PATH, WORKSPACE_PATH):
            self.embedded.append((src, source))
        else:
            self.other.append(source)

    def inline_loader(self, page):
        if [path for path, _ in self.embedded] != [LOADER_PATH, WORKSPACE_PATH]:
            raise ValueError(f"{page} needs one embedded loader followed by one workspace")
        (_, factory), (_, workspace) = self.embedded
        body = FACTORY.fullmatch(factory)
        methods = INSTALLER.findall(workspace)
        if (not body or len(methods) != 1 or workspace.count("installItemReleaseLoader") != 2
                or workspace.count(LOADER_PATH) != 1 or not EXPORT.search(workspace)
                or not any(CALL.search(script) for script in self.other)):
            raise ValueError(f"{page} has an unrecognized embedded installer or consumer")
        loader = body[1]
        check_guards(loader)
        pair = (digest(loader), digest(methods[0]))
        if pair not in REVIEWED_INLINE:
            raise ValueError(f"{page} unreviewed Item loader/installer SHA-256 pair {pair}")
        # The reviewed method returns before its legacy script request when
        # the inline factory is present. It is one consumer, not two.
        return f"inline sha256={pair[0]} workspace={digest(workspace)}"


def check_guards(loader):
    for guard in RELEASE_GUARDS:
        if guard not in loader:
            raise ValueError(f"Production loader lacks required guard {guard!r}")
    if PER_ARTIFACT_KV.search(loader):
        raise ValueError("Production item loader still reads per-artifact KV values")


def on_site(url, root):
    target, site = urlsplit(url), urlsplit(root)
    return target.scheme == "https" and target.netloc == site.netloc


class SiteRedirects(HTTPRedirectHandler):
    def __init__(self, root):
        self.root = root

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not on_site(newurl, self.root):
            raise ValueError("Item consumer resource redirected off the Item site")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def read_url(url, root):
    if not on_site(url, root):
        raise ValueError("Item consumer resource must be served by the Item site")
    opener = build_opener(SiteRedirects(root))
    request = Request(url, headers={"Cache-Control": "no-cache"})
    for attempt in range(3):
        delay = 2 * (attempt + 1)
        try:
            with opener.open(request, timeout=15) as response:
                path = urlsplit(url).path
                mime = response.headers.get_content_type()
                if path.endswith(".js") and mime not in JAVASCRIPT_TYPES:
                    raise ValueError(f"{urlsplit(url).path} did not return JavaScript")
                if path.endswith(".html") and mime != "text/html":
                    raise ValueError(f"{path} did not return HTML")
                return response.read().decode("utf-8")
        except HTTPError as error:
            error.close()
            if attempt == 2 or (error.code != 429 and error.code < 500):
                raise
            hint = (error.headers or {}).get("Retry-After")
            if hint is not None:
                pause = retry_after_seconds(hint.strip(), time.time())
                if pause is None or pause > 60:
                    raise ValueError("Item consumer Retry-After invalid or exceeds retry budget") from None
                delay = max(delay, pause)
        except (URLError, TimeoutError, IncompleteRead):
            if attempt == 2:
                raise
        time.sleep(delay)
    raise RuntimeError("Unreachable Item consumer retry state")


def verify(root, read=read_url):
    root = root.rstrip("/") + "/"
    pages = ("index.html", "item.html")
    resources = {}

    def read_script(url):
        if not on_site(url, root):
            raise ValueError("Item consumer script must be served by the Item site")
        if url not in resources:
            resources[url] = read(url, root)
        return resources[url]

    def entrypoint_loader(page):
        page_url = urljoin(root, page)
        scripts = ScriptSources()
        scripts.feed(read(page_url, root))
        urls = [urljoin(page_url, src) for src in scripts.sources]
        loaders = [url for url in urls if urlsplit(url).path == LOADER_PATH]
        workspaces = [url for url in urls if urlsplit(url).path == WORKSPACE_PATH]
        scripts.close()
        if scripts.script is not None or any(RESERVED.search(code) for code in scripts.other):
            raise ValueError(f"{page} contains an incomplete or extra Item loader")
        if scripts.embedded:
            if loaders or workspaces:
                raise ValueError(f"{page} mixes embedded and external Item loaders")
            return scripts.inline_loader(page)
        if len(workspaces) > 1:
            raise ValueError(f"{page} references more than one Item workspace script")
        for workspace in workspaces:
            source = read_script(workspace)
            if LOADER_PATH not in source:
                continue
            paths = [src for _, src in BOOTSTRAP_ASSIGNMENT.findall(source)
                     if urlsplit(urljoin(page_url, src)).path == LOADER_PATH]
            if len(paths) != 1 or "document.head.append(script)" not in source:
                raise ValueError(f"{page} has an unrecognized item release loader bootstrap")
            loaders.append(urljoin(page_url, paths[0]))
        if len(loaders) != 1:
            raise ValueError(f"{page} must load exactly one item release loader")
        return loaders[0]

    first, second = (entrypoint_loader(page) for page in pages)
    if first != second:
        raise ValueError("Item pages reference different loader revisions")
    if not first.startswith("inline "):
        check_guards(read_script(first))
    return first


def verify_checkout(directory):
    """Exercise the production verifier against generated Item files, offline."""
    base = Path(directory).resolve(strict=True)

    def read(url, root):
        path = (base / urlsplit(url).path.lstrip("/")).resolve(strict=True)
        path.relative_to(base)
        return path.read_text(encoding="utf-8")

    return verify("https://item.wfspeed.run/", read)


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--checkout":
            print("Local Item preflight:", verify_checkout(sys.argv[2]))
            sys.exit(0)
        if len(sys.argv) != 1:
            raise SystemExit("usage: verify_item_consumer_loader.py [--checkout DIR]")
        verified = verify(os.environ["ITEM_SITE_ROOT"])
    except (OSError, ValueError, IncompleteRead) as error:
        raise SystemExit(f"{error}; refusing publication") from error
    print(f"Both deployed Item pages use the same verified loader: {verified}")

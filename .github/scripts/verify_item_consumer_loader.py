"""Check the deployed Item entrypoints before publishing a data pointer."""

import os
import re
import time
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


LOADER_PATH = "/js/item-release-loader.js"
WORKSPACE_PATH = "/js/item-workspace.js"
BOOTSTRAP_ASSIGNMENT = re.compile(r"(?m)^\s*script\.src\s*=\s*(['\"])([^'\"]+)\1;")
RELEASE_GUARDS = ("release artifact hash mismatch", "verified release hash unavailable", "item_release_meta")
PER_ARTIFACT_KV = re.compile(r"IT_CDN\s*\+\s*encodeURIComponent\(\s*artifact\.(?:key|kv_key)")
JAVASCRIPT_TYPES = {"application/javascript", "text/javascript", "application/x-javascript"}


class ScriptSources(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sources = []

    def handle_starttag(self, tag, attributes):
        if tag == "script":
            attrs = dict(attributes)
            if attrs.get("src") and attrs.get("type", "") in ("", "text/javascript", "application/javascript", "module"):
                self.sources.append(attrs["src"])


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
        try:
            with opener.open(request, timeout=15) as response:
                if urlsplit(url).path.endswith(".js") and response.headers.get_content_type() not in JAVASCRIPT_TYPES:
                    raise ValueError(f"{urlsplit(url).path} did not return JavaScript")
                return response.read().decode("utf-8")
        except HTTPError as error:
            error.close()
            if attempt == 2 or (error.code != 429 and error.code < 500):
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(2 * (attempt + 1))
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
    loader = read_script(first)
    for guard in RELEASE_GUARDS:
        if guard not in loader:
            raise ValueError(f"Production loader lacks required guard {guard!r}")
    if PER_ARTIFACT_KV.search(loader):
        raise ValueError("Production item loader still reads per-artifact KV values")
    return first


if __name__ == "__main__":
    try:
        verified = verify(os.environ["ITEM_SITE_ROOT"])
    except (OSError, ValueError) as error:
        raise SystemExit(f"{error}; refusing publication") from error
    print(f"Both deployed Item pages use the same verified loader: {verified}")

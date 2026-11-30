import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from verify_item_consumer_loader import RELEASE_GUARDS, SiteRedirects, read_url, verify


ROOT = "https://item.wfspeed.run/"
LOADER = "/js/item-release-loader.js?v=1"
WORKSPACE = "/js/item-workspace.js?v=2"


def script(src):
    return f'<script src="{src}"></script>'


def bootstrap(src):
    return f"const script = document.createElement('script');\nscript.src = '{src}';\ndocument.head.append(script);"


class ItemConsumerLoaderTests(unittest.TestCase):
    def setUp(self):
        self.responses = {
            "/index.html": script(WORKSPACE),
            "/item.html": script(WORKSPACE),
            WORKSPACE: bootstrap(LOADER),
            LOADER: "\n".join(RELEASE_GUARDS),
        }

    def verify(self):
        def read(url, root):
            self.assertTrue(url.startswith(root), "an off-site fetch must be rejected before the request")
            return self.responses[url[len(root) - 1:]]

        return verify(ROOT, read)

    def test_follows_the_workspace_script_from_both_deployed_entrypoints(self):
        self.assertEqual(self.verify(), ROOT.rstrip("/") + LOADER)

    def test_accepts_the_previous_static_loader(self):
        self.responses["/index.html"] = script(LOADER)
        self.responses["/item.html"] = script(LOADER) + script(WORKSPACE)
        self.responses[WORKSPACE] = "window.ITWorkspace = {};"
        self.assertEqual(self.verify(), ROOT.rstrip("/") + LOADER)

    def test_rejects_missing_duplicate_and_mismatching_loader_revisions(self):
        for entry, reason in (
            (f"<!-- {script(LOADER)} -->", "load exactly one"),
            (script(WORKSPACE) + script(LOADER), "load exactly one"),
            (script("/js/item-release-loader.js?v=next"), "different loader revisions"),
        ):
            with self.subTest(entry=entry):
                self.responses["/item.html"] = entry
                with self.assertRaisesRegex(ValueError, reason):
                    self.verify()

    def test_rejects_off_site_bootstrap_and_loader(self):
        self.responses["/index.html"] = script("https://example.net" + WORKSPACE)
        with self.assertRaisesRegex(ValueError, "served by the Item site"):
            self.verify()
        self.responses["/index.html"] = script(WORKSPACE)
        self.responses[WORKSPACE] = bootstrap("https://example.net" + LOADER)
        with self.assertRaisesRegex(ValueError, "served by the Item site"):
            self.verify()

    def test_rejects_unrecognized_loader_wiring_and_guard_regressions(self):
        self.responses[WORKSPACE] = f"const loader = '{LOADER}';"
        with self.assertRaisesRegex(ValueError, "unrecognized item release loader bootstrap"):
            self.verify()
        self.responses[WORKSPACE] = bootstrap(LOADER)
        self.responses[LOADER] = "\n".join(RELEASE_GUARDS[:-1])
        with self.assertRaisesRegex(ValueError, "lacks required guard"):
            self.verify()
        self.responses[LOADER] += "\nitem_release_meta\nIT_CDN + encodeURIComponent(artifact.kv_key)"
        with self.assertRaisesRegex(ValueError, "per-artifact KV"):
            self.verify()


class ItemConsumerTransportTests(unittest.TestCase):
    url = ROOT.rstrip("/") + LOADER

    @patch("verify_item_consumer_loader.time.sleep")
    @patch("verify_item_consumer_loader.build_opener")
    def test_retries_transient_http_failures(self, build_opener, sleep):
        response = MagicMock()
        response.headers.get_content_type.return_value = "application/javascript"
        response.read.return_value = b"const loader = {};"
        context = MagicMock()
        context.__enter__.return_value = response
        request = build_opener.return_value.open
        request.side_effect = [HTTPError(self.url, status, "fixture", {}, None) for status in (429, 503)] + [context]

        self.assertEqual(read_url(self.url, ROOT), "const loader = {};")
        self.assertEqual(request.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 4])

    @patch("verify_item_consumer_loader.build_opener")
    def test_rejects_html_returned_in_place_of_a_script(self, build_opener):
        request = build_opener.return_value.open
        response = request.return_value.__enter__.return_value
        response.headers.get_content_type.return_value = "text/html"
        with self.assertRaisesRegex(ValueError, "did not return JavaScript"):
            read_url(self.url, ROOT)
        request.assert_called_once()

    def test_blocks_off_site_redirect_before_following_it(self):
        handler = SiteRedirects(ROOT)
        for redirect in ("https://example.net/loader.js", "http://item.wfspeed.run/loader.js"):
            with self.subTest(redirect=redirect), self.assertRaisesRegex(ValueError, "redirected off"):
                handler.redirect_request(Request(self.url), None, 302, "fixture", {}, redirect)


if __name__ == "__main__":
    unittest.main()

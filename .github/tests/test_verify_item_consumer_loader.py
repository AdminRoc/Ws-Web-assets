import os
from hashlib import sha256
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from verify_item_consumer_loader import RELEASE_GUARDS, SiteRedirects, read_url, verify, verify_checkout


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


def embedded(loader, workspace):
    return (
        f'<script data-item-source="/js/item-release-loader.js">\n'
        f'window.installItemReleaseLoader = function () {{\n{loader}\n}};\n</script>\n'
        f'<script data-item-source="/js/item-workspace.js">\n{workspace}\n</script>\n'
        '<script>const loader = window.ITWorkspace.loadArtifactLoader();</script>'
    )


class EmbeddedConsumerTests(unittest.TestCase):
    def setUp(self):
        self.loader = '\n'.join(f'check("{g}");' for g in RELEASE_GUARDS)
        self.method = (
            'function loadArtifactLoader() {\n'
            '    if (typeof window.installItemReleaseLoader === "function") {\n'
            '      window.installItemReleaseLoader();\n'
            '      return window.itFetch;\n'
            '    }\n'
            f'    {bootstrap(LOADER)}\n  }}'
        )
        self.workspace = (
            f'(function () {{\n  {self.method}\n'
            '  window.ITWorkspace = { loadArtifactLoader, select };\n})();'
        )
        self.page = embedded(self.loader, self.workspace)
        self.calls = []

    def read(self, url, root):
        self.calls.append(url)
        return {ROOT+'index.html': self.page, ROOT+'item.html': self.second}[url]

    def check(self, second, loader=None, method=None):
        # Only the compact synthetic pair is trusted here. The optional checkout
        # test below exercises the production digests without mocks.
        self.second = second
        def digest(s):
            return sha256(s.strip().encode()).hexdigest()
        pair = (digest(loader or self.loader), digest(method or self.method))
        with patch('verify_item_consumer_loader.REVIEWED_INLINE', {pair}):
            return verify(ROOT, self.read)

    def test_local_loader_is_lazy_and_does_not_require_the_legacy_url(self):
        self.assertIn('inline', self.check(self.page.replace('\n', '\r\n')))
        self.assertEqual(self.calls, [ROOT+'index.html', ROOT+'item.html'])

    def test_rejects_hidden_missing_duplicate_or_hybrid_loaders(self):
        loader, workspace = self.page.split('</script>', 1)
        for bad in (
            '<!-- '+self.page+' -->', '<template>'+self.page+'</template>',
            '<textarea>'+self.page+'</textarea>', '<noscript>'+self.page+'</noscript>',
            self.page.replace('<script ', '<script type="application/json" ', 1),
            self.page.replace('<script ', '<script nomodule ', 1),
            self.page.replace('<script ', '<script src="/unused.js" ', 1),
            self.page.replace('data-item-source=', 'data-bogus=', 1),
            self.page.replace(self.loader, ''),
            workspace, loader+'</script>', workspace+loader+'</script>',
            self.page*2, self.page+script(LOADER), self.page+script(WORKSPACE),
            self.page+'<script>window.installItemReleaseLoader = function () {};</script>',
            self.page.replace('/js/item-workspace.js', 'https://example.net/js/item-workspace.js'),
            self.page.replace('window.ITWorkspace.loadArtifactLoader()', 'null'),
            self.page.replace('loadArtifactLoader, select', 'select'),
        ):
            with self.subTest(bad=bad[:65]), self.assertRaises(ValueError):
                self.check(bad)

    def test_identical_broken_deployments_cannot_pass_by_matching_each_other(self):
        good = self.page
        for bad in (
            good.replace('item_release_meta', 'wrong_pointer'),
            good.replace('check(', '//check('),
            good.replace('window.installItemReleaseLoader();', 'return;'),
            good.replace('document.head.append(script);', ''),
            good.replace(LOADER, 'https://example.net'+LOADER),
            good.replace('function () {', 'function () { return;', 1),
        ):
            self.page = bad
            with self.subTest(bad=bad[:120]), self.assertRaises(ValueError):
                self.check(bad)

    def test_even_reviewed_code_must_not_bypass_old_guards(self):
        for bad in (self.loader.replace(RELEASE_GUARDS[0], 'ok'),
                    self.loader+'\nIT_CDN + encodeURIComponent(artifact.kv_key)'):
            self.page = embedded(bad, self.workspace)
            with self.assertRaisesRegex(ValueError, 'required guard|per-artifact KV'):
                self.check(self.page, loader=bad)

    def test_two_entrypoints_must_agree_on_the_embedded_contract(self):
        with self.assertRaisesRegex(ValueError, 'different loader revisions'):
            self.check(self.page.replace('select', 'openRelic'))


ITEM = Path(os.environ.get('ITEM_CHECKOUT') or Path(__file__).resolve().parents[3] / 'Ws-Web-item')


@unittest.skipUnless(os.environ.get('ITEM_CHECKOUT') or ITEM.is_dir(), 'requires sibling Ws-Web-item or ITEM_CHECKOUT')
class CheckoutTests(unittest.TestCase):
    def test_real_generated_entries_with_no_network(self):
        with patch('verify_item_consumer_loader.build_opener', side_effect=AssertionError('network')):
            self.assertTrue(verify_checkout(ITEM).startswith('inline sha256='))

    def test_unreviewed_reader_or_installer_fails_even_if_both_pages_change(self):
        pages = {name: (ITEM / name).read_text(encoding='utf-8') for name in ('index.html', 'item.html')}
        for marker in ('window.installItemReleaseLoader = function () {\n', '  function loadArtifactLoader() {'):
            for changed in (['index.html'], ['item.html'], list(pages)):
                with self.subTest(marker=marker, changed=changed):
                    def read(url, root):
                        name = url.removeprefix(root)
                        html = pages[name]
                        self.assertEqual(html.count(marker), 1)
                        return html.replace(marker, marker + '/* changed */') if name in changed else html
                    with self.assertRaisesRegex(ValueError, 'unreviewed Item'):
                        verify(ROOT, read)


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

    @patch("verify_item_consumer_loader.time.sleep")
    @patch("verify_item_consumer_loader.build_opener")
    def test_respects_retry_after_and_stops_on_invalid_or_excessive_delay(self, build_opener, sleep):
        request = build_opener.return_value.open
        request.side_effect = [HTTPError(self.url, code, "fixture", {"Retry-After": delay}, None)
                               for code, delay in [(429, "11"), (503, "300"), (503, "unknown"), (403, "30")]]
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, "Retry-After"):
                read_url(self.url, ROOT)
        with self.assertRaises(HTTPError):
            read_url(self.url, ROOT)
        sleep.assert_called_once_with(11)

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

import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import dispatch_item_followups as followups


class Response:
    status = 204

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class ItemFollowupTests(unittest.TestCase):
    def run_case(self, responses):
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "summary.md"
            with (patch.object(followups, "urlopen", side_effect=responses) as request,
                  contextlib.redirect_stdout(io.StringIO())):
                result = followups.dispatch_followups("fixture-token", receipt)
            summary = receipt.read_text(encoding="utf-8")
        self.assertNotIn("fixture-token", summary)
        for call in request.call_args_list:
            self.assertEqual(call.args[0].get_method(), "POST")
        return result, summary, [call.args[0].full_url.rsplit("/", 2)[-2] for call in request.call_args_list]

    def test_no_replay_or_main_site_dispatch_on_uncertain_response(self):
        result, receipt, requests = self.run_case([TimeoutError("details"), Response()])
        self.assertEqual(result, 1)
        self.assertEqual(requests, ["sync-item-kv.yml"])
        self.assertIn("sync-item-kv.yml dispatch unconfirmed: timeout", receipt)
        self.assertNotIn("verify-public-item-release.yml", receipt)

    def test_only_dispatch_the_assets_publisher(self):
        result, receipt, requests = self.run_case([Response()])
        self.assertEqual(result, 0)
        self.assertEqual(requests, ["sync-item-kv.yml"])
        self.assertIn("dispatch accepted http=204", receipt)

    def test_long_retry_after_no_replay(self):
        blocked = HTTPError("https://api.github.com/", 429, "rate limited", {"Retry-After": "300"}, None)
        result, receipt, requests = self.run_case([blocked])
        self.assertEqual(result, 1)
        self.assertEqual(requests, ["sync-item-kv.yml"])
        self.assertIn("retry_after=300", receipt)
        self.assertIn("Periodic sync", receipt)


if __name__ == "__main__":
    unittest.main()

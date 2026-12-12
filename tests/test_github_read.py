"""Offline checks for the GitHub read policy shared by pipeline guards."""

import io
from email.utils import formatdate
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))
import github_read


class GitHubReadTests(unittest.TestCase):
    now = 1800000000

    def test_primary_quota_requires_the_later_reset_or_retry_after(self):
        error = HTTPError("https://api.github.com/", 403, "Forbidden", {
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(self.now + 300),
            "Retry-After": formatdate(self.now + 45, usegmt=True),
        }, None)
        failure = github_read.http_failure(error, now=self.now)
        self.assertEqual((failure.kind, failure.delay, failure.retry_after), ("primary-rate-limit", 300, 45))

    def test_headerless_throttling_and_permission_denial_stay_distinct(self):
        for status, body, kind, delay in (
            (403, b'{"message":"API rate limit exceeded"}', "primary-rate-limit", 60),
            (403, b'{"message":"You have exceeded a secondary rate limit"}', "secondary-rate-limit", 60),
            (429, b'{}', "secondary-rate-limit", 60),
            (403, b'{"message":"Resource not accessible by integration"}', "permission", 0),
        ):
            with self.subTest(status=status, kind=kind):
                error = HTTPError("https://api.github.com/", status, "Rejected", {}, io.BytesIO(body))
                with error:
                    failure = github_read.http_failure(error, now=self.now)
                self.assertEqual((failure.kind, failure.delay), (kind, delay))
                self.assertNotIn("Resource not accessible", str(failure))

    @patch.object(github_read, "urlopen", side_effect=URLError(TimeoutError()))
    def test_network_timeout_is_a_bounded_read_failure(self, urlopen):
        request = Request("https://api.github.com/")
        with self.assertRaisesRegex(github_read.ReadFailure, "^timeout$"):
            github_read.json_once(request, 4)
        urlopen.assert_called_once_with(request, timeout=4)

    @patch.object(github_read.time, "sleep")
    @patch.object(github_read.time, "monotonic", return_value=100)
    def test_long_server_backoff_stops_within_the_shared_budget(self, _clock, sleep):
        read = Mock(side_effect=github_read.ReadFailure("primary-rate-limit", 403, 300, retry_after=300))
        with self.assertRaisesRegex(RuntimeError, r"attempt=1 .*retry_after=300 time-budget no retry"):
            github_read.bounded_read(read, "producer history", 200)
        read.assert_called_once_with(12)
        sleep.assert_not_called()

    @patch.object(github_read.time, "sleep")
    @patch.object(github_read.time, "monotonic", return_value=100)
    def test_secondary_limits_keep_backing_off_even_with_a_repeated_header(self, _clock, sleep):
        limited = github_read.ReadFailure("secondary-rate-limit", 429, 20, retry_after=20)
        read = Mock(side_effect=[limited, limited, {"ready": True}])
        self.assertEqual(github_read.bounded_read(read, "producer history", 200), {"ready": True})
        self.assertEqual(sleep.call_args_list, [call(20), call(40)])

    @patch.object(github_read.time, "sleep")
    @patch.object(github_read.time, "monotonic", return_value=100)
    def test_ordinary_permission_denial_is_not_retried(self, _clock, sleep):
        read = Mock(side_effect=github_read.ReadFailure("permission", 403))
        with self.assertRaisesRegex(RuntimeError, "permission http=403"):
            github_read.bounded_read(read, "producer history", 200)
        read.assert_called_once_with(12)
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()

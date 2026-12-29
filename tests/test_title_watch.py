import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import title_watch as titles
import glyph_issues as issues


def row(key, title="Sample <NAME>"):
    return {"uniqueName": "A/" + key, "title": title}


class TestTitles(unittest.TestCase):
    def test_baseline_and_placeholders(self):
        known = titles.baseline()
        rows = [row(key) for key in known] + [row("Later", None)]
        self.assertEqual(titles.compare(rows, known), {})
        rows[-1]["title"] = "<NAME> Ready"
        self.assertEqual(titles.compare(rows, known), {"Later": "… Ready"})

    def test_incomplete_or_ambiguous(self):
        for rows in ([], {}, [row("A", None)], [row("A"), row("A")],
                     [row("A"), row("new", "@everyone")], [row("A"), row("bad key")]):
            with self.assertRaises(ValueError):
                titles.compare(rows, {"A"})

    @patch.object(issues, "api")
    def test_known_or_empty_no_issue_access(self, api):
        titles.publish({})
        titles.publish({next(iter(titles.baseline())): "Already known"})
        api.assert_not_called()

    @patch.object(issues, "api")
    def test_notification_isolated_from_glyphs(self, api):
        receipts = [dict(user={"login": issues.BOT}, title=issues.TITLE,
                         number=1, body=issues.marker([issues.fingerprint("A")]), state="closed")]
        def handle(route, data=None):
            if route.startswith("?"):
                return receipts, False
            if route == "":
                receipts.append(dict(data, user={"login": issues.BOT}, number=2, state="open",
                                     assignees=[{"login": issues.OWNER}]))
            return receipts[-1], False
        api.side_effect = handle
        titles.publish({"A": "Sample", "B": "Another"})
        self.assertEqual(len(receipts), 2)
        digest = receipts[-1]
        self.assertEqual(issues.receipt(digest["body"], titles.MARK),
                         {issues.fingerprint("A"), issues.fingerprint("B")})
        digest.update(state="closed", assignees=[])
        titles.publish({"A": "Sample"})
        self.assertEqual(len(receipts), 2)

    def test_no_address_in_errors(self):
        with patch.dict("os.environ", TITLE_CATALOG_URL="invalid"):
            with self.assertRaises(SystemExit) as error:
                titles.collect()
            self.assertNotIn("invalid", str(error.exception))

    @patch.object(issues, "api")
    def test_channel_reuses_receipt_and_repairs_assignment(self, api):
        receipts = []
        def handle(route, data=None):
            if route.startswith("?"):
                return receipts, False
            if route == "":
                receipts.append(dict(data, number=1, state="open", user={"login": issues.BOT},
                                     assignees=[{"login": issues.OWNER}]))
            if route == "/1/assignees":
                receipts[0]["assignees"] = [{"login": issues.OWNER}]
            return receipts[0], False
        api.side_effect = handle
        titles.test_channel()
        self.assertEqual(receipts[0]["title"], titles.TEST)
        receipts[0].update(state="closed", assignees=[])
        titles.test_channel()
        self.assertEqual(len(receipts), 1)
        self.assertTrue(issues.assigned(receipts[0]))
        receipts[0]["body"] = "damaged"
        with self.assertRaises(ValueError):
            titles.test_channel()


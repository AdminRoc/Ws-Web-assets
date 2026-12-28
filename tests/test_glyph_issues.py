import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import glyph_issues as g
import glyph_watch as w


class Issues(unittest.TestCase):
    def setUp(self):
        self.rows = []
        self.a, self.b = w.ROOT + "New", w.ROOT + "new"
        self.fail = ""
        mock = patch.object(g, "api", side_effect=self.api)
        self.calls = mock.start()
        self.addCleanup(mock.stop)
        images = patch.object(g, "fetch", side_effect=OSError)
        images.start()
        self.addCleanup(images.stop)

    def test_image_links(self):
        icon = "/Lotus/test.png"
        self.assertTrue(g.image_link(icon, {icon: {"forumName": "abc"}}).endswith("/abc.png"))
        self.assertTrue(g.image_link(icon, {icon: {"contentHash": "123"}}).endswith("test.png!123"))
        self.assertIsNone(g.image_link(icon, {icon: {"forumName": "../bad"}}))

    def report(self, *keys):
        return dict(revision="a"*40, found={k: dict(key="@someone", icon="/same.png", origin="上游") for k in keys})

    def api(self, route, data=None):
        if route.startswith("?"):
            self.assertIn("state=all", route)
            return self.rows, False
        if route == "":
            self.assertEqual(data["assignees"], [g.OWNER])
            self.rows.append(dict(data, number=len(self.rows)+1, state="open",
                                  user={"login": g.BOT}, assignees=[] if self.fail else [{"login": g.OWNER}]))
            if self.fail == "timeout":
                raise TimeoutError
            return self.rows[-1], False
        row = self.rows[int(route.split("/")[1])-1]
        if route.endswith("/assignees") and self.fail != "denied":
            row["assignees"] = [{"login": g.OWNER}]
        return row, False

    def test_known_and_empty(self):
        g.publish(self.report())
        g.publish(self.report(next(iter(w.baseline()))))
        self.calls.assert_not_called()

    def test_closed_overlap_case_and_markdown(self):
        g.publish(self.report(self.a))
        self.rows[0]["state"] = "closed"
        self.rows[0]["assignees"] = []
        g.publish(self.report(self.a, self.b))
        g.publish(self.report(self.b, self.a))
        self.assertEqual(len(self.rows), 2)
        self.assertEqual(g.receipt(self.rows[1]["body"]), {g.fingerprint(self.b)})
        self.assertNotIn("@someone", self.rows[0]["body"])
        self.assertFalse(self.rows[0]["assignees"])

    def test_one_digest(self):
        g.publish(self.report(self.b, self.a))
        self.assertEqual(len(self.rows), 1)
        self.assertEqual(len(g.receipt(self.rows[0]["body"])), 2)

    def test_timeout_after_commit(self):
        self.fail = "timeout"
        with self.assertRaises(TimeoutError):
            g.publish(self.report(self.a))
        self.fail = ""
        g.publish(self.report(self.a))
        self.assertEqual(len(self.rows), 1)
        self.assertTrue(g.assigned(self.rows[0]))

    def test_assignment_not_silent(self):
        self.fail = "denied"
        with self.assertRaises(RuntimeError):
            g.publish(self.report(self.a))
        self.fail = ""
        g.publish(self.report(self.a))
        self.assertEqual(len(self.rows), 1)

    def test_bad_receipt(self):
        g.publish(self.report(self.a))
        self.rows[0]["body"] = self.rows[0]["body"].replace(g.fingerprint(self.a), "a"*64)
        with self.assertRaises(ValueError):
            g.publish(self.report(self.b))
        self.assertEqual(len(self.rows), 1)

    def test_ignore_other_authors_and_pr(self):
        g.publish(self.report(self.a))
        self.rows[0]["user"]["login"] = "other"
        self.rows.append(dict(self.rows[0], user={"login": g.BOT}, pull_request={}, number=2))
        g.publish(self.report(self.a))
        self.assertEqual(len(self.rows), 3)

    def test_history_incomplete(self):
        self.calls.side_effect = [([], True)]
        with self.assertRaises(ValueError):
            g.publish(self.report(self.a))
        self.assertEqual(self.calls.call_count, 1)

    def test_pagination(self):
        g.publish(self.report(self.a))
        page = [dict(number=n, user={"login": "other"}) for n in range(2, 102)]
        self.calls.side_effect = [(page, True), (self.rows, False)]
        g.publish(self.report(self.a))
        self.calls.side_effect = [(page, True), (page, False)]
        with self.assertRaises(ValueError):
            g.publish(self.report(self.a))

    def test_malformed(self):
        for report in [self.report("bad"), self.report(*(self.a+str(i) for i in range(101))),
                       dict(self.report(self.a), revision="main")]:
            with self.assertRaises(ValueError):
                g.publish(report)
        self.calls.assert_not_called()

    def test_notification_only(self):
        with patch.object(w, "scan", side_effect=AssertionError):
            g.test_channel()
            g.test_channel()
        self.assertEqual(len(self.rows), 1)
        self.assertNotIn(g.MARK, self.rows[0]["body"])
        g.publish(self.report(self.a))
        self.assertEqual(len(self.rows), 2)

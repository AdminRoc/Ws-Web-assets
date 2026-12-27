"""Offline tests. No network or mailbox is required."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/scripts"))
import glyph_watch as w


class GlyphWatch(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / "receipt"
        self.known = w.baseline()
        self.a = w.ROOT + "NewA"
        self.b = w.ROOT + "NewB"
        self.rows = dict.fromkeys(self.known, {"icon": "/known", "name": "/known"})
        self.item = {"icon": "/new.png", "name": "/NewName", "base": w.BASE}

    def report(self, *names):
        return dict(revision="a" * 40, found=w.detect(
            self.known, self.rows, self.rows | dict.fromkeys(names, self.item), set()))

    def test_source_lag_filtering_and_duplicate_paths(self):
        page = self.rows | {self.a: self.item, self.b: self.item}
        upstream = self.rows | {self.b: self.item, w.ROOT+"C": self.item,
                               w.ROOT+"D": dict(self.item, icon=w.SYMBOL),
                               w.ROOT+"E": dict(self.item, icon="/retired.png")}
        result = w.detect(self.known, page, upstream, {"/retired.png"})
        self.assertEqual({p: v["origin"] for p, v in result.items()},
                         {self.a: "页面", self.b: "双方", w.ROOT+"C": "上游"})

    def test_partial_or_mass_change_stops(self):
        for left, right in [({}, self.rows), (self.rows, {})]:
            with self.assertRaises(ValueError):
                w.detect(self.known, left, right, set())
        with self.assertRaises(ValueError):
            self.report(*(w.ROOT + str(i) for i in range(101)))

    def test_page_rules_and_typed_entries(self):
        html = w.FEED + w.BASE + w.SYMBOL + ' item.icon in exclude const exclude = {"/old":true,};'
        self.assertEqual(w.exclusions(html), {"/old"})
        with self.assertRaises(ValueError):
            w.exclusions("unavailable")
        raw = json.dumps({self.a: self.item, self.b: {"base": "/Other"}})
        self.assertEqual(w.definitions(raw), {self.a: self.item})
        with self.assertRaises(ValueError):
            w.definitions(json.dumps({self.a+"\n": self.item}))

    def test_revision_and_label(self):
        rows = {p: self.item for p in self.known}
        answers = ["html", json.dumps(rows), json.dumps({"sha": "b"*40}),
                   json.dumps(rows | {self.a: self.item}), '{"/NewName":"新浮印"}']
        with patch.object(w, "fetch", side_effect=answers) as read, patch.object(w, "exclusions", return_value=set()):
            report = w.scan()
        self.assertEqual(report["found"][self.a]["label"], "新浮印")
        for call in read.call_args_list[-2:]:
            self.assertIn("/" + "b"*40 + "/", call.args[0])

    @patch.object(w, "send")
    def test_zero_then_batch_then_only_new(self, send):
        self.assertFalse(w.notify(self.report(), self.file))
        send.assert_not_called()
        self.assertTrue(w.notify(self.report(self.a), self.file))
        self.assertFalse(w.notify(self.report(self.a), self.file))
        self.assertTrue(w.notify(self.report(self.a, self.b), self.file))
        self.assertEqual(send.call_count, 2)
        self.assertNotIn(self.a, send.call_args.args[1])
        self.assertIn(self.b, send.call_args.args[1])
        self.assertEqual(set(self.file.read_text().splitlines()), {self.a, self.b})

    def test_failed_mail_retries_batch(self):
        report = self.report(self.a, self.b)
        with patch.object(w, "send", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            w.notify(report, self.file)
        self.assertFalse(self.file.exists())
        with patch.object(w, "send") as send:
            self.assertTrue(w.notify(report, self.file))
            send.assert_called_once()
            self.assertIn(self.a, send.call_args.args[1])
            self.assertIn(self.b, send.call_args.args[1])

    def test_mail_transport(self):
        config = dict(GLYPH_SMTP_HOST="example.invalid", GLYPH_SMTP_USER="demo",
                      GLYPH_SMTP_PASSWORD="test", GLYPH_FROM="a@example.invalid", GLYPH_TO="b@example.invalid")
        for port, transport in [("465","SMTP_SSL"), ("587","SMTP")]:
            with patch.dict(w.os.environ, dict(config, GLYPH_SMTP_PORT=port)), patch.object(w.smtplib, transport) as connect:
                client = connect.return_value
                client.send_message.return_value = {}
                w.send("测试", "模拟邮件")
                self.assertEqual(client.starttls.called, port=="587")
                client.login.assert_called_once()
                client.send_message.return_value = {"refused": (550, b"failure")}
                with self.assertRaises(RuntimeError):
                    w.send("测试", "模拟邮件")

    def test_duplicate_definition_is_not_silently_replaced(self):
        key = json.dumps(self.a)
        with self.assertRaises(ValueError):
            w.definitions("{" + key + ":{}, " + key + ":{}}")

    def test_invalid_revision_stops_before_export(self):
        with patch.object(w, "fetch", side_effect=["page", "{}", '{"sha":"main"}']) as read, \
                patch.object(w, "exclusions", return_value=set()), self.assertRaises(ValueError):
            w.scan()
        self.assertEqual(read.call_count, 3)

    def test_preview_does_not_notify_or_emit_runner_commands(self):
        report = self.report(self.a)
        report["found"][self.a]["icon"] = "::warning::from-feed"
        with patch.object(w, "scan", return_value=report), patch.object(w, "send") as send, \
                patch.object(sys, "argv", ["glyph_watch.py"]), patch("builtins.print") as output:
            w.main()
        send.assert_not_called()
        self.assertIn("| ::warning::from-feed", [c.args[0] for c in output.call_args_list])

    def test_registry_import_never_forgets(self):
        names = sorted(self.known)
        data = dict(entries=[{"path": p, "id": n} for n,p in enumerate(names[:-2], 1)],
                    nextId=len(names)-1, aliases={names[-2]:1}, excluded={names[-1]:"omit"})
        registry = self.file.with_name("registry.json")
        registry.write_text(json.dumps(data))
        w.sync(registry, self.file)
        self.assertEqual(w.baseline(self.file), self.known)
        data["entries"][0]["path"] = self.a
        registry.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            w.sync(registry, self.file)
        self.assertEqual(w.baseline(self.file), self.known)

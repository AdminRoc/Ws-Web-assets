import base64
import importlib.util
import json
import pathlib
import socket
import tempfile
import unittest
import urllib.error
from urllib.parse import parse_qs, urlsplit
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "item_release_pointer", ROOT / ".github/scripts/publish_item_release_pointer.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class ReleaseIdentityTests(unittest.TestCase):
    def test_rejects_incomplete_or_misbound_release_before_payload_reads(self):
        for defect in ("subset", "extra", "swapped", "wrong_key", "bad_id", "empty"):
            with self.subTest(defect=defect):
                release = json.loads((ROOT / MODULE.RELEASE_PATH).read_bytes())
                entries = release["artifacts"]
                item = entries["wm-items"]
                if defect == "subset":
                    entries.pop("drops-index")
                elif defect == "extra":
                    entries["other"] = item
                elif defect == "swapped":
                    item["path"] = entries["drops-index"]["path"]
                elif defect == "wrong_key":
                    item["kv_key"] = "other"
                elif defect == "empty":
                    item["bytes"] = 0
                identity = {k: v for k, v in release.items() if k != "release_id"}
                release["release_id"] = ("0" * 40 if defect == "bad_id" else
                    MODULE.sha(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode())[:40])
                with mock.patch.object(MODULE, "get", return_value=json.dumps(release).encode()) as get:
                    with self.assertRaisesRegex(SystemExit, "contract|identity"):
                        MODULE.read_pinned_payloads("a" * 40)
                    self.assertEqual(get.call_count, 1)


class ArtifactReadTests(unittest.TestCase):
    @mock.patch.object(MODULE.time, "sleep")
    def test_transient_service_errors_recheck_pinned_bytes_without_repair(self, wait):
        raw = b"complete"
        pointer = {"assets_revision": "a" * 40, "snapshot": {"slot": "b", "files": {
            "file": {"start": 0, "count": 1, "sha256": MODULE.sha(raw)}
        }}}
        errors = [urllib.error.HTTPError("https://example.test", 503, "busy", header, None)
                  for header in ({"Retry-After": "7"}, {})]
        with (mock.patch.object(MODULE, "current_pointer", return_value=pointer),
              mock.patch.object(MODULE.time, "time_ns", side_effect=[101,102,103]),
              mock.patch.object(MODULE.urllib.request, "urlopen", side_effect=errors+[Response(raw)]) as request):
            MODULE.verify_current_snapshot(pointer, {"file": raw})
        self.assertEqual([c.args[0] for c in wait.call_args_list], [7, 4])
        reads = [call.args[0] for call in request.call_args_list]
        self.assertTrue(all(r.get_method()=="GET" for r in reads))
        self.assertEqual(len({r.full_url for r in reads}), 3)
        self.assertEqual(len({r.full_url.split("&v=")[0] for r in reads}), 1)

    def test_retry_deadline_and_hard_rejections(self):
        for code, hint, count in ((503,"300",1),(503,None,4),(403,None,1),(429,"300",1),(509,None,1),(404,None,1)):
            headers = {"Retry-After":hint} if hint else {}
            failure = urllib.error.HTTPError("https://example.test", code, "busy", headers, None)
            with (self.subTest(code=code, hint=hint), mock.patch.object(MODULE.time, "sleep"),
                  mock.patch.object(MODULE.urllib.request, "urlopen", side_effect=failure) as request,
                  self.assertRaises((SystemExit, urllib.error.HTTPError))):
                MODULE.get("https://example.test")
            self.assertEqual(request.call_count,count)

    def test_http_date_and_elapsed_budget(self):
        failure = urllib.error.HTTPError("https://example.test", 503, "busy",
                                         {"Retry-After":"Thu, 01 Jan 1970 00:00:09 GMT"},None)
        with (mock.patch.object(MODULE.time,"time",return_value=1),
              mock.patch.object(MODULE.time,"sleep") as wait,
              mock.patch.object(MODULE.urllib.request,"urlopen",side_effect=[failure,Response()])):
            self.assertEqual(MODULE.get("https://example.test"), b"ok")
            wait.assert_called_once_with(8)
        with (mock.patch.object(MODULE.time,"monotonic",side_effect=[0,0,104]),
              mock.patch.object(MODULE.time,"sleep") as wait,
              mock.patch.object(MODULE.urllib.request,"urlopen",side_effect=TimeoutError()) as request,
              self.assertRaises(SystemExit)):
            MODULE.get("https://example.test")
        wait.assert_not_called()
        request.assert_called_once()


class UncertainWriteTests(unittest.TestCase):
    def test_missing_base_never_bootstraps_an_existing_site(self):
        for previous in [None, {"snapshot":{"slot":"a"}}, {"generation":"1","snapshot":{"slot":"a","switched_at":"bad"}}]:
            with (self.subTest(previous=previous), mock.patch.object(MODULE.urllib.request, "urlopen") as send,
                  mock.patch.object(MODULE.time, "sleep"), self.assertRaisesRegex(SystemExit, "active release")):
                MODULE.stage_snapshot("c"*40, previous, {"x":b"x"}, "fixture", {})
            send.assert_not_called()

    def test_ambiguous_post_waits_for_propagation_and_checks_original_base(self):
        for scenario in ("visible", "delayed", "absent", "changed", "retry-after", "quota", "read-failed", "reset"):
            active = {"generation":"17","snapshot":{"slot":"a","switched_at":0}}
            missing = urllib.error.HTTPError("https://fixture.invalid",404,"absent",{},None)
            busy = urllib.error.HTTPError("https://fixture.invalid",503,"busy",{"X-WFS-Stage":"chunk-write"},None)
            reads = [missing, b"x"]
            writes = [busy, Response()]
            if scenario in ("delayed", "absent", "changed"):
                reads = [missing, missing, b"x" if scenario == "delayed" else missing]
            if scenario == "read-failed":
                reads = [missing, TimeoutError()]
            if scenario == "quota":
                writes = [urllib.error.HTTPError("https://fixture.invalid",509,"quota",{},None)]
            if scenario == "retry-after":
                writes = [urllib.error.HTTPError("https://fixture.invalid",503,"busy",{"Retry-After":"400"},None)]
            if scenario == "reset":
                writes = [ConnectionResetError()]
            with (self.subTest(scenario=scenario), mock.patch.object(MODULE, "get", side_effect=reads),
                  mock.patch.object(MODULE, "snapshot_file", return_value=b"x"),
                  mock.patch.object(MODULE, "current_pointer", return_value=None if scenario=="changed" else active),
                  mock.patch.object(MODULE.time,"sleep") as wait,
                  mock.patch.object(MODULE.urllib.request,"urlopen", side_effect=writes) as send):
                if scenario in ("changed", "retry-after", "read-failed", "quota"):
                    with self.assertRaises((SystemExit, TimeoutError, urllib.error.HTTPError)):
                        MODULE.stage_snapshot("c"*40,active,{"x":b"x"},"fixture",{})
                else:
                    MODULE.stage_snapshot("c"*40,active,{"x":b"x"},"fixture",{})
                self.assertEqual(send.call_count,2 if scenario=="absent" else 1)
                self.assertEqual(send.call_args.args[0].get_header("X-wfs-base"), "a:17")
                if scenario in ("delayed","absent","changed"):
                    self.assertGreaterEqual(sum(call.args[0] for call in wait.call_args_list[:2]), 65)

    def test_diagnostics_are_allowlisted_and_retry_clock_is_bounded(self):
        self.assertEqual(MODULE.edge_stage(urllib.error.HTTPError("u",503,"busy",{"X-WFS-Stage":"private"},None)), "unmarked")
        self.assertEqual(MODULE.edge_stage(urllib.error.HTTPError("u",503,"busy",{"X-WFS-Stage":"chunk-write"},None)), "chunk-write")
        with mock.patch.object(MODULE.time, "time", return_value=1):
            self.assertEqual(MODULE.retry_delay("Thu, 01 Jan 1970 00:00:09 GMT",5),8)
        with self.assertRaises(SystemExit):
            MODULE.retry_delay("bad", 5)


class Response:
    def __init__(self, body=b"ok"):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.body


class ProtectedSlotTests(unittest.TestCase):
    def setUp(self):
        self.base = {"generation": "17", "snapshot": {"slot": "a", "switched_at": 1000000}}
        self.now = 1120
        self.missing = urllib.error.HTTPError("https://fixture.invalid", 404, "absent", {}, None)
        self.conflict = urllib.error.HTTPError("https://fixture.invalid", 409, "conflict",
                                               {"X-WFS-Stage": "slot-cooldown", "Retry-After":"2"}, None)
        patch = lambda *a, **k: self.enterContext(mock.patch.object(*a, **k))
        patch(MODULE.time, "time", side_effect=lambda: self.now)
        self.wait = patch(MODULE.time, "sleep", side_effect=self.advance)
        self.head = patch(MODULE, "verify_remote_head")
        self.active = patch(MODULE, "current_pointer", return_value=self.base)
        self.read = patch(MODULE, "get", side_effect=[self.missing, self.missing])
        self.file = patch(MODULE, "snapshot_file", return_value=b"x")
        self.send = patch(MODULE.urllib.request, "urlopen", side_effect=[self.conflict, Response()])

    def advance(self, seconds):
        self.now += seconds

    def stage(self):
        return MODULE.stage_snapshot("c"*40, self.base, {"x": b"x"}, "fixture", {})

    def test_waits_before_first_write_and_rechecks_both_guards(self):
        def send(request, timeout):
            self.assertEqual(self.now, 1182)
            self.head.assert_called_once_with("c"*40)
            self.active.assert_called_once()
            self.assertEqual(request.get_header("X-wfs-base"), "a:17")
            return Response()
        self.send.side_effect = send
        self.assertEqual(self.stage()["slot"], "b")
        self.assertEqual(self.send.call_count, 1)

    def test_future_clock_never_writes(self):
        self.now = 996
        with self.assertRaises(SystemExit):
            self.stage()
        self.send.assert_not_called()
        self.wait.assert_not_called()

    def test_moved_head_during_protection(self):
        self.head.side_effect = SystemExit("moved")
        with self.assertRaises(SystemExit):
            self.stage()
        self.send.assert_not_called()

    def test_changed_slot_before_first_write(self):
        self.active.return_value = dict(self.base, generation="18")
        with self.assertRaises(SystemExit):
            self.stage()
        self.send.assert_not_called()

    def test_one_fenced_replay_only_after_confirmed_absence(self):
        self.stage()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.head.call_count, 2)
        self.assertEqual(self.wait.call_args_list, [mock.call(62), mock.call(65), mock.call(65)])
        self.assertIs(self.send.call_args_list[0].args[0], self.send.call_args_list[1].args[0])
        self.assertEqual(self.file.call_count, 2)

    def test_visible_after_conflict_skips_replay(self):
        self.read.side_effect = [self.missing, b"x"]
        self.stage()
        self.send.assert_called_once()
        self.assertEqual(self.file.call_count, 2)

    def test_changed_generation_or_switch_time_never_replays(self):
        self.now = 1190
        for reads in range(3):
            with self.subTest(reads=reads):
                self.now = 1190
                self.active.side_effect = [self.base]*reads + [dict(self.base, generation="18")]
                self.send.reset_mock()
                self.send.side_effect = self.conflict
                self.read.side_effect = self.missing
                with self.assertRaises(SystemExit):
                    self.stage()
                self.send.assert_called_once()

    def test_pointer_switch_during_readback_stops_retry(self):
        self.now = 1183
        self.active.side_effect = [self.base, self.base,
                                   dict(self.base, snapshot={"slot":"a","switched_at":1000001})]
        with self.assertRaisesRegex(SystemExit, "changed before conflict retry"):
            self.stage()
        self.send.assert_called_once()

    def test_valid_retry_after_is_a_floor_not_a_reset_of_budget(self):
        self.conflict.headers["Retry-After"] = "90"
        self.stage()
        self.assertIn(mock.call(90), self.wait.call_args_list)
        self.assertEqual(self.send.call_count, 2)

    def test_second_shard_does_not_get_another_conflict_budget(self):
        self.now = 1184
        self.read.side_effect = self.missing
        self.send.side_effect = [self.conflict, Response(), self.conflict]
        with self.assertRaises(urllib.error.HTTPError):
            MODULE.stage_snapshot("c"*40,self.base,{"x":b"x","y":b"y"},"fixture",{})
        self.assertEqual(self.send.call_count,3)
        self.wait.assert_called_once_with(65)

    def test_repeated_conflict_is_fatal(self):
        self.send.side_effect = self.conflict
        with self.assertRaises(urllib.error.HTTPError):
            self.stage()
        self.assertEqual(self.send.call_count, 2)

    def test_ambiguous_or_invalid_reads_never_replay(self):
        for outcome in (b"other", TimeoutError(), ConnectionResetError()):
            self.now = 1185
            self.read.side_effect = [self.missing, outcome]
            self.send.reset_mock()
            self.send.side_effect = self.conflict
            with self.assertRaises((SystemExit, TimeoutError, ConnectionResetError)):
                self.stage()
            self.send.assert_called_once()

    def test_old_unmarked_other_stage_and_excessive_retry_after(self):
        for age, headers in [(246, {"X-WFS-Stage":"slot-cooldown","Retry-After":"2"}), (190, {}),
                             (190, {"X-WFS-Stage":"base-read","Retry-After":"1"}),
                             (190, {"X-WFS-Stage":"slot-cooldown"}),
                             (190, {"X-WFS-Stage":"slot-cooldown","Retry-After":"400"}),
                             (190, {"X-WFS-Stage":"chunk-write"}),
                             (190, {"X-WFS-Stage":"base-read", "Retry-After":"400"})]:
            self.now = 1000 + age
            self.read.side_effect = self.missing
            self.send.reset_mock()
            self.send.side_effect = urllib.error.HTTPError("https://fixture.invalid",409,"busy",headers,None)
            with self.assertRaises((SystemExit, urllib.error.HTTPError)):
                self.stage()
            self.send.assert_called_once()
            self.wait.assert_not_called()


class ItemPointerTests(unittest.TestCase):
    @mock.patch.object(MODULE.time, "sleep")
    @mock.patch.object(MODULE.urllib.request, "urlopen")
    def test_get_retries_transient_timeout(self, urlopen, sleep):
        urlopen.side_effect = [socket.timeout("temporary"), Response()]
        self.assertEqual(MODULE.get("https://example.test", attempts=2, delay=0), b"ok")
        self.assertEqual(urlopen.call_count, 2)
        sleep.assert_called_once_with(0)

    def test_identity_ignores_generation_only(self):
        base = {
            "schema_version": 1,
            "source_repository": "Ws-Web",
            "assets_release_path": "data/item/item-release.json",
            "assets_revision": "a" * 40,
            "release_id": "release",
            "artifacts": {"one": {"path": "one.json", "sha256": "b" * 64, "bytes": 1}},
        }
        newer = dict(base, generation="new", assets_revision="a" * 40)
        older = dict(base, generation="old", assets_revision="b" * 40)
        self.assertEqual(MODULE.immutable_identity(newer), MODULE.immutable_identity(older))

    @mock.patch.object(MODULE.time, "sleep")
    def test_readback_accepts_the_same_snapshot_with_provider_timestamp(self, _sleep):
        expected = {"release_id": "same", "generation": "new", "snapshot": {"slot": "b"}}
        actual = dict(expected, snapshot={"slot": "b", "switched_at": "2026-11-30T00:00:00Z"})
        with mock.patch.object(MODULE, "current_pointer", return_value=actual):
            MODULE.verify_pointer_after_write(expected, attempts=1, delay=0)

    @mock.patch.object(MODULE.time, "sleep")
    def test_readback_rejects_the_same_release_with_an_old_generation_or_slot(self, _sleep):
        expected = {"release_id": "same", "generation": "new", "snapshot": {"slot": "b"}}
        for actual in (dict(expected, generation="old"), dict(expected, snapshot={"slot": "a"})):
            with self.subTest(actual=actual), mock.patch.object(MODULE, "current_pointer", return_value=actual):
                with self.assertRaisesRegex(SystemExit, "pointer readback mismatch"):
                    MODULE.verify_pointer_after_write(expected, attempts=1, delay=0)

    @mock.patch.object(MODULE.time, "sleep")
    def test_readback_waits_for_exact_expected_value(self, _sleep):
        expected = {"release_id": "new", "generation": "2"}
        with mock.patch.object(MODULE, "current_pointer", side_effect=[None, expected]):
            MODULE.verify_pointer_after_write(expected, attempts=2, delay=0)

    @mock.patch.object(MODULE.time, "sleep")
    def test_readback_rejects_persistent_old_release(self, _sleep):
        expected = {"release_id": "new", "generation": "2"}
        old = {"release_id": "old", "generation": "1"}
        with mock.patch.object(MODULE, "current_pointer", return_value=old):
            with self.assertRaises(SystemExit):
                MODULE.verify_pointer_after_write(expected, attempts=2, delay=0)

    @mock.patch.object(MODULE.time, "sleep")
    @mock.patch.object(MODULE.urllib.request, "urlopen")
    def test_get_stops_on_missing_data_or_quota_rejection(self, urlopen, sleep):
        for status in (404, 429, 509):
            with self.subTest(status=status):
                urlopen.reset_mock()
                urlopen.side_effect = urllib.error.HTTPError("https://example.test", status, "rejected", {}, None)
                with self.assertRaises(urllib.error.HTTPError):
                    MODULE.get("https://example.test", attempts=4, delay=0)
                urlopen.assert_called_once()
        sleep.assert_not_called()


    @mock.patch.object(MODULE.time, "sleep")
    def test_only_confirmed_same_release_damage_allows_restaging(self, _sleep):
        raw = b"complete git bytes"
        payloads = {"wm-items.json": raw}
        active = {
            "assets_revision": "a" * 40, "generation": "1",
            "snapshot": {"slot": "a", "files": {
                "wm-items.json": {"start": 21, "count": 1, "sha256": MODULE.sha(raw)}
            }},
        }
        missing = urllib.error.HTTPError("https://example.test", 404, "missing", {}, None)
        for response in (raw, missing, b"broken bytes", urllib.error.URLError("network")):
            with self.subTest(response=type(response)):
                with mock.patch.object(MODULE, "snapshot_file", side_effect=[
                    response, response
                ]), mock.patch.object(MODULE, "current_pointer", return_value=active):
                    if isinstance(response, urllib.error.URLError) and response is not missing:
                        with self.assertRaises(urllib.error.URLError):
                            MODULE.current_snapshot_healthy(active, payloads)
                    else:
                        self.assertEqual(MODULE.current_snapshot_healthy(active, payloads), response == raw)

        with mock.patch.object(MODULE, "snapshot_file", side_effect=[missing, missing]), mock.patch.object(
            MODULE, "current_pointer", return_value=dict(active, generation="2")
        ):
            with self.assertRaisesRegex(SystemExit, "pointer changed"):
                MODULE.current_snapshot_healthy(active, payloads)

    @mock.patch.object(MODULE.time, "sleep")
    def test_known_damage_must_persist_before_any_repair(self, _sleep):
        raw = b"complete git bytes"
        active = {"assets_revision": "a" * 40, "snapshot": {"slot": "a", "files": {
            "wm-items.json": {"start": 21, "count": 1, "sha256": MODULE.sha(raw)}
        }}}
        missing = urllib.error.HTTPError("https://example.test", 404, "missing", {}, None)
        with mock.patch.object(MODULE, "snapshot_file", side_effect=[missing, raw]), mock.patch.object(
            MODULE, "current_pointer", return_value=active
        ):
            self.assertTrue(MODULE.current_snapshot_healthy(active, {"wm-items.json": raw}))

    def test_read_only_check_rejects_active_data_drift_without_touching_the_writer(self):
        raw = b"pinned"
        release = {"schema_version": 1, "source_repository": "Ws-Web", "artifacts": {"wm-items": {}}}
        active = dict(release, assets_revision="a" * 40, generation="2", snapshot={"slot": "b", "files": {
            "wm-items.json": {"start": 21, "count": 1, "sha256": MODULE.sha(raw)},
        }})
        with (mock.patch.object(MODULE, "current_pointer", return_value=active),
              mock.patch.object(MODULE, "read_pinned_payloads", return_value=(release, {"wm-items.json": raw})) as pinned,
              mock.patch.object(MODULE, "snapshot_file", side_effect=[raw, b"wrong"]),
              mock.patch.object(MODULE, "stage_snapshot") as stage,
              mock.patch.object(MODULE.urllib.request, "urlopen") as urlopen):
            MODULE.main(["--verify-current"])
            with self.assertRaisesRegex(SystemExit, "bytes differ"):
                MODULE.main(["--verify-current"])
        self.assertEqual(pinned.call_args_list, [mock.call(active["assets_revision"])] * 2)
        stage.assert_not_called()
        urlopen.assert_not_called()


    def test_actual_publisher_rebuilds_a_missing_file_without_writing_the_active_slot(self):
        for failure_stage in ("none", "before-switch", "throttled-staging", "after-switch", "transient-after-switch"):
            with self.subTest(failure_stage=failure_stage), tempfile.TemporaryDirectory() as folder:
                raw = b"x" * MODULE.CHUNK_BYTES + b"tail"
                new, old = "b" * 40, "a" * 40
                release = {
                    "schema_version": 1, "source_repository": "Ws-Web",
                    "assets_release_path": MODULE.RELEASE_PATH,
                    "artifacts": {"wm-items": {"path": "data/item/wm-items.json",
                                               "delivery": "raw-only",
                                               "bytes": len(raw), "sha256": MODULE.sha(raw)}},
                }
                release["release_id"] = MODULE.sha(json.dumps(release, sort_keys=True, separators=(",", ":")).encode())[:40]
                release_raw = json.dumps(release).encode()
                active = dict(release, assets_revision=old, generation="1", snapshot={"slot": "a", "switched_at": 0, "files": {
                    "item-release.json": {"start": 0, "count": 1, "sha256": MODULE.sha(release_raw)},
                    "wm-items.json": {"start": 21, "count": 2, "sha256": MODULE.sha(raw)},
                }})
                observed = active
                chunks = {("a", 0): release_raw, ("a", 22): b"tail"}
                writes = []
                verified_catalog = False
                active_reads = 0
                root = pathlib.Path(folder)
                (root / "item-artifact-contract.json").write_text(json.dumps({
                    "source_repository": "Ws-Web",
                    "artifacts": [{"id": "wm-items", "asset_path": "data/item/wm-items.json",
                                   "delivery": "raw-only"}],
                }), encoding="utf-8")
                descriptor = root / MODULE.RELEASE_PATH
                descriptor.parent.mkdir(parents=True)
                descriptor.write_bytes(release_raw)

                def open_request(request, **kwargs):
                    nonlocal observed, verified_catalog, active_reads
                    url = urlsplit(request.full_url)
                    if url.netloc == "raw.githubusercontent.com":
                        return Response(release_raw if url.path.endswith("/item-release.json") else raw)
                    if url.path == "/api/kv":
                        return Response(json.dumps(observed).encode())
                    if url.path == "/api/update-kv":
                        self.assertTrue(verified_catalog)
                        observed = json.loads(json.loads(request.data)["value"])
                        self.assertEqual(observed["snapshot"]["slot"], "b")
                        self.assertEqual(observed["assets_revision"], new)
                        self.assertEqual(observed["release_id"], active["release_id"])
                        writes.append("pointer")
                        return Response()
                    query = parse_qs(url.query)
                    slot = query["slot"][0]
                    start, count = int(query["start"][0]), int(query["count"][0])
                    if request.get_method() == "POST":
                        self.assertEqual(slot, "b")
                        chunks[slot, start] = base64.b64decode(request.data, validate=True)
                        writes.append("chunk")
                        return Response()
                    found = [chunks.get((slot, index)) for index in range(start, start + count)]
                    if any(part is None for part in found):
                        raise urllib.error.HTTPError(request.full_url, 404, "missing", {}, None)
                    payload = b"".join(found)
                    if slot == "b" and count == 2:
                        if observed["generation"] == "1" and failure_stage == "before-switch":
                            raise urllib.error.HTTPError(request.full_url, 404, "missing", {}, None)
                        if observed["generation"] == "1" and failure_stage == "throttled-staging":
                            raise urllib.error.HTTPError(request.full_url, 429, "limited", {"Retry-After": "300"}, None)
                        if observed["generation"] == "2":
                            active_reads += 1
                            if failure_stage == "after-switch" or (
                                failure_stage == "transient-after-switch" and active_reads == 1
                            ):
                                raise urllib.error.HTTPError(request.full_url, 404, "missing", {}, None)
                        verified_catalog = payload == raw
                    return Response(payload)

                with (mock.patch.object(MODULE, "ROOT", root),
                      mock.patch.object(MODULE.subprocess, "check_output", return_value=new),
                      mock.patch.object(MODULE, "verify_remote_head"),
                      mock.patch.object(MODULE.urllib.request, "urlopen", side_effect=open_request),
                      mock.patch.object(MODULE.time, "sleep"),
                      mock.patch.dict(MODULE.os.environ, {"GITHUB_RUN_ID": "2", "KV_WRITE_TOKEN": "fixture"})):
                    if failure_stage == "before-switch":
                        with self.assertRaisesRegex(SystemExit, "snapshot readback mismatch"):
                            MODULE.main()
                    elif failure_stage == "throttled-staging":
                        with self.assertRaises(urllib.error.HTTPError) as error:
                            MODULE.main()
                        self.assertEqual(error.exception.code, 429)
                    elif failure_stage == "after-switch":
                        with self.assertRaisesRegex(SystemExit, "active snapshot readback"):
                            MODULE.main()
                    else:
                        MODULE.main()
                self.assertIn("chunk", writes)
                did_switch = failure_stage not in ("before-switch", "throttled-staging")
                self.assertEqual(writes.count("pointer"), int(did_switch))
                self.assertEqual(observed["generation"], "2" if did_switch else "1")
                self.assertEqual(active_reads, {"none": 1, "before-switch": 0, "throttled-staging": 0,
                                               "after-switch": 2, "transient-after-switch": 2}[failure_stage])
                if failure_stage == "throttled-staging":
                    self.assertEqual(writes, ["chunk", "chunk", "chunk"])
                self.assertEqual({key: val for key, val in chunks.items() if key[0] == "a"},
                                 {("a", 0): release_raw, ("a", 22): b"tail"})


class SnapshotCapacityTests(unittest.TestCase):
    def test_settled_404_rechecks_only_pending_chunks_then_proves_the_whole_slot(self):
        previous = {"generation":"1", "snapshot": {"slot": "a", "switched_at": 0}}
        missing = urllib.error.HTTPError("https://example.test", 404, "missing", {}, None)
        with (mock.patch.object(MODULE, "get", side_effect=[b"x", b"y", missing]),
              mock.patch.object(MODULE, "snapshot_file", side_effect=[b"x", b"y", b"x", missing, b"x", b"y"]),
              mock.patch.object(MODULE, "current_pointer", return_value=previous),
              mock.patch.object(MODULE.time, "sleep") as wait,
              mock.patch.object(MODULE.urllib.request, "urlopen", return_value=Response()) as send):
            layout = MODULE.stage_snapshot("b" * 40, previous, {"a": b"x", "b": b"y"}, "fixture", {})
            self.assertEqual(layout["slot"], "b")
            self.assertEqual(wait.call_args_list, [mock.call(65), mock.call(65)])
            self.assertEqual(send.call_count, 1)
            self.assertIn("slot=b&start=1&count=1", send.call_args.args[0].full_url)

    def test_candidate_must_still_match_after_propagation_before_switch(self):
        previous = {"generation":"1", "snapshot": {"slot": "a", "switched_at": 0}}
        with (mock.patch.object(MODULE, "get", return_value=b"x"),
              mock.patch.object(MODULE, "snapshot_file", side_effect=[b"x", b"bad"]) as read_file,
              mock.patch.object(MODULE, "current_pointer", return_value=previous),
              mock.patch.object(MODULE.time, "sleep") as wait,
              mock.patch.object(MODULE.urllib.request, "urlopen") as send):
            with self.assertRaisesRegex(SystemExit, "settled"):
                MODULE.stage_snapshot("b" * 40, previous, {"sample": b"x"}, "fixture", {})
            self.assertEqual(read_file.call_count, 2)
            wait.assert_called_once_with(65)
            send.assert_not_called()

    def test_changed_pointer_during_propagation_aborts_before_switch(self):
        previous = {"generation":"1", "snapshot": {"slot": "a", "switched_at": 0}}
        with (mock.patch.object(MODULE, "get", return_value=b"x"),
              mock.patch.object(MODULE, "snapshot_file", return_value=b"x"),
              mock.patch.object(MODULE, "current_pointer", return_value={"snapshot": {"slot": "b"}}),
              mock.patch.object(MODULE.time, "sleep"),
              mock.patch.object(MODULE.urllib.request, "urlopen") as send):
            with self.assertRaisesRegex(SystemExit, "changed"):
                MODULE.stage_snapshot("b" * 40, previous, {"sample": b"x"}, "fixture", {})
            send.assert_not_called()

    def test_repeated_release_plans_reuse_two_slots_and_ignore_unused_tails(self):
        active, keys = None, set()
        for generation in range(80):
            size = (64, 3, 1, 64)[generation % 4]
            payloads = {str(i): b"x" for i in range(size)}
            layout, chunks = MODULE.plan_snapshot(active, payloads, {"release_id": str(generation)})
            self.assertEqual(layout["slot"], "ab"[generation % 2])
            self.assertEqual(len(chunks), size)
            self.assertEqual(set(layout["files"]), set(payloads))
            for name, file in layout["files"].items():
                self.assertEqual((file["start"], file["count"]), (int(name), 1))
                keys.add((layout["slot"], file["start"]))
            active = {"snapshot": layout}
        self.assertEqual(len(keys), 128)

    def test_overflow_stops_before_staging(self):
        cases = [
            ({"item": b"x"}, {"extra": "界" * 21844}, "64 KiB"),
            ({str(i): b"x" for i in range(65)}, {}, "two-slot"),
            ({"huge": b"x" * (16 * MODULE.CHUNK_BYTES + 1)}, {}, "supported size"),
            ({"empty": b""}, {}, "supported size"),
        ]
        with mock.patch.object(MODULE.urllib.request, "urlopen") as send:
            for data, pointer, error in cases:
                with self.subTest(error=error), self.assertRaisesRegex(SystemExit, error):
                    MODULE.stage_snapshot("a" * 40, None, data, "fixture", pointer)
            send.assert_not_called()

    def test_invalid_previous_slot_cannot_select_a_destination(self):
        with self.assertRaisesRegex(SystemExit, "active slot"):
            MODULE.plan_snapshot({"snapshot": {"slot": "invalid"}}, {"x": b"x"}, {})


if __name__ == "__main__":
    unittest.main()

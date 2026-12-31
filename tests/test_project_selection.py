"""AO-339 同一临时安装的分散工位、只读选位及跨进程写入竞争。"""
import copy
import fcntl
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bootstrap import product_state, station_registry
from workflow import archive_store, execution, jira_backfill, project_rules, project_selection, station_operation, task_store
import test_external_acceptance as external


def begin(station, issue="TAP-90001", issue_id="90001"):
    with station_operation.takeover_lock(station, issue):
        return station_operation.begin(station, "takeover", "op-select-takeover", 0,
            {"issue_key": issue, "jira_snapshot": {"issue": {"id": issue_id}}})


def race(station, issue, session, ready, answers):
    """不同进程、不同会话、不同票号，但原生 Jira 任务 ID 相同。"""
    os.environ[execution.SESSION_ENV] = session
    save, reserve = station_operation.save, archive_store.reserve

    def reserved(*args):
        result = reserve(*args)
        ready.wait(timeout=15)
        return result

    def at_intent(base, operation):
        # 写入原操作的整个窗口必须持有跨位锁，不能仅在查询时串行。
        directory = project_rules.product_root_from_station(base) / ".local"
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return save(base, operation)
            raise AssertionError("保存意图时未持有分派锁")
        finally:
            os.close(fd)

    try:
        with mock.patch.object(station_operation, "save", side_effect=at_intent), \
             mock.patch.object(archive_store, "reserve", side_effect=reserved):
            begin(station, issue)
        answers.put("created")
    except ValueError as error:
        answers.put(str(error))


class ProjectSelectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.product = self.root / "install"
        self.left, self.right = self.root / "a" / "station", self.root / "z station"
        for name in ("contracts", "projects/tapdata", "policies"):
            shutil.copytree(ROOT / name, self.product / name)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.product, check=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-qm", "fixture", "--allow-empty"], cwd=self.product, check=True)
        self.ref = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.product, text=True).strip()
        product_state.save(self.product, {"schema_version": 2, "mode": "installed", "repository": "fixture",
            "tracking_branch": "main", "current_ref": self.ref, "previous_ref": None, "source_pool": str(self.root / "pool")})
        station_registry.initialize_registry(self.product)
        for path, identity, agents in ((self.left, "a", ["codex", "claude"]), (self.right, "b", ["codex"])):
            (path / "source").mkdir(parents=True)
            task_store.initialize_current(path)
            self.change(path, "station.json", schema_version=4, station_id=identity * 32,
                        product_root=str(self.product), source_pool=str(self.root / "pool"),
                        project="tapdata", agents=agents)
            self.change(path, "init.json", product_ref=self.ref, station_state_epoch=39)
            station_registry.register(self.product, path)
        environment = mock.patch.dict(os.environ, {execution.SESSION_ENV: "c" * 32})
        environment.start()
        self.addCleanup(environment.stop)

    def change(self, path, name, **data):
        target = task_store.state_path(path) / name
        original = json.loads(target.read_text()) if target.exists() else {}
        task_store._write_json_atomic(target, dict(original, **data))

    def select(self, key=external.ISSUE, agent=None):
        return project_selection.select(self.product, "tapdata", key, agent=agent)

    def session(self, row, key=external.ISSUE, **overrides):
        target = {name: row[name] for name in ("station", "station_id", "project", "product_root")}
        target.update(project_selection.session_target(row, key))
        target.update(overrides)
        return mock.patch.dict(os.environ, {execution.PROJECT_TARGET: json.dumps(target),
                                           execution.SESSION_ENV: "e" * 32})

    def claim(self):
        return execution.claim(self.left, "接手会话", execution.status(self.left)["control_digest"],
                               "agent:核实原会话停写", "user:交接")

    def test_source_marker_cannot_replace_product_identity_during_writes(self):
        begin(self.left)
        other = external.ExternalAcceptanceTests()
        other.base = self.right
        packet = other.backfill_packet()
        (self.product / ".agentic-ops-source").write_text("source\n")
        path = product_state.state_path(self.product)
        identity = product_state.load(self.product)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "产品"):
            project_selection.require_owner(self.right, external.ISSUE, "90001")
        with self.assertRaisesRegex(ValueError, "产品"):
            other.prepare(packet)
        with self.assertRaisesRegex(ValueError, "产品"):
            begin(self.right)
        self.assertFalse(jira_backfill.state_path(self.right).exists())
        self.assertIsNone(station_operation.read(self.right))
        self.assertEqual("unclaimed", execution.status(self.right)["status"])
        product_state.save(self.product, identity)
        with self.assertRaisesRegex(ValueError, "原工位"):
            begin(self.right)

    def test_dispatch_exempts_only_an_explicit_source_product(self):
        path = product_state.state_path(self.product)
        source = dict(product_state.load(self.product), mode="source")
        station_registry.registry_path(self.product).unlink()
        path.unlink()

        def reject():
            with self.assertRaisesRegex(ValueError, "产品"):
                project_selection.require_owner(self.right, external.ISSUE, "90001")

        reject()
        path.mkdir()
        reject()
        path.rmdir()
        original = self.root / "source.json"
        original.write_text(json.dumps(source))
        path.symlink_to(original)
        reject()
        path.unlink()
        for invalid in ("{", "null", '{"mode":"source"}', '{"mode":"installed",' + json.dumps(source)[1:]):
            with self.subTest(invalid=invalid):
                path.write_text(invalid)
                reject()
        product_state.save(self.product, source)
        with project_selection.dispatch(self.right, external.ISSUE) as stations:
            self.assertEqual((str(self.right),), stations)

    def test_pending_legacy_coordination_and_preflight_work_are_not_idle(self):
        from types import SimpleNamespace
        from workflow import jira_coordination, jira_worklog
        from test_jira_coordination import LegacyCoordinationTests
        old = LegacyCoordinationTests()
        old.ws = self.left
        packet = old.install()
        match = self.select("TAP-123")
        self.assertEqual("resume", match["status"])
        self.assertEqual("coordination", match["stations"][0]["pending_writes"][0]["kind"])
        with self.session(match["stations"][0], "TAP-124"), self.assertRaisesRegex(ValueError, "其它票"):
            self.claim()
        with self.assertRaisesRegex(ValueError, "原工位"):
            begin(self.right, "TAP-123", "123")
        jira_coordination.retire(self.left, old.observation(packet), "user:retire", "old:stopped")
        retired = self.select()["stations"][0]
        self.assertFalse(retired.get("coordination_required"))
        self.assertEqual([], retired["pending_writes"])
        self.assertTrue(retired["claimed_by_other_session"])
        state = jira_worklog.load(self.left, "TAP-123")
        jira_worklog.start(state, "segment1", "takeover", "接管预检", execution.session_id())
        jira_worklog.save(self.left, state)
        match = self.select("TAP-123")
        self.assertEqual(str(self.left), match["station"])
        self.assertEqual("worklog", match["stations"][0]["pending_writes"][0]["kind"])
        with self.session(match["stations"][0], "TAP-124"), self.assertRaisesRegex(ValueError, "其它票"):
            self.claim()
        args = SimpleNamespace(action="start", dir=self.right, expected_run_id=None, issue_key="TAP-123",
                               category="takeover", summary="接管预检", segment_id="segment2")
        with self.assertRaisesRegex(ValueError, "原工位"):
            jira_worklog.command(args)
        self.assertEqual([], jira_worklog.all_pending(self.right))

    def test_overview_and_ranking_are_read_only(self):
        self.change(self.right, "init.json", product_ref="f" * 40)
        (self.right / "source" / "existing").mkdir()
        before = {p: p.read_bytes() for base in (self.left, self.right) for p in base.rglob("*") if p.is_file()}
        self.assertEqual("overview", self.select(None)["status"])
        self.assertEqual(str(self.right), self.select(agent="codex")["station"])
        self.assertEqual(str(self.left), self.select(agent="claude")["station"])
        preferred = project_selection.select(self.product, "tapdata", external.ISSUE, preferred_agents={"claude"})
        self.assertEqual(str(self.left), preferred["station"])
        self.assertEqual("unavailable", self.select(agent="other")["status"])
        self.assertEqual(before, {p: p.read_bytes() for base in (self.left, self.right)
                                  for p in base.rglob("*") if p.is_file()})
        (self.left / "source" / "existing").mkdir()
        self.assertEqual(str(self.left), self.select()["station"])
        with self.assertRaisesRegex(ValueError, "不属于"):
            self.select("OTHER-1")

    def test_registered_scope_drift_duplicate_and_missing(self):
        registry = station_registry.registry_path(self.product)
        self.change(self.right, "station.json", station_id="a" * 32)
        self.assertEqual("unverified", self.select()["status"])
        self.assertEqual([], self.select()["stations"])
        with self.assertRaisesRegex(ValueError, "重复"):
            begin(self.left)
        self.change(self.right, "station.json", station_id="b" * 32, product_root=str(self.root))
        self.assertEqual("unverified", self.select()["status"])
        self.assertIsNone(self.select()["station"])
        station_registry.unregister(self.product, self.right)
        self.change(self.right, "station.json", product_root=str(self.product))
        self.assertEqual([str(self.left)], [row["station"] for row in self.select()["stations"]])
        with self.assertRaisesRegex(ValueError, "未登记"):
            begin(self.right)
        station_registry.register(self.product, self.root / "offline")
        self.assertEqual("unverified", self.select()["status"])
        registry.unlink()
        for action in (self.select, lambda: begin(self.left)):
            with self.assertRaisesRegex(ValueError, "清单缺失"):
                action()
        self.assertFalse(registry.exists())

    def test_original_operation_before_current_and_different_session(self):
        original = begin(self.right)
        self.assertIsNone(task_store.read_task(self.right))
        with mock.patch.dict(os.environ, {execution.SESSION_ENV: "d" * 32}):
            result = self.select(agent="claude")
            self.assertEqual(("resume", str(self.right)), (result["status"], result["station"]))
            self.assertTrue(result["stations"][1]["claimed_by_other_session"])
            with self.assertRaisesRegex(ValueError, "执行接管"):
                begin(self.right)
        self.assertEqual(original, begin(self.right))
        with self.assertRaisesRegex(ValueError, "原工位"):
            begin(self.left, issue_id="777")
        self.assertIsNone(station_operation.read(self.left))
        self.assertEqual("running", begin(self.left, "TAP-123", "123")["status"])

    def test_conflicting_old_runs_stop_writes_without_borrowing_ownership(self):
        for path, run in ((self.left, "run-left"), (self.right, "run-right")):
            task_store.compare_and_set(path, 0, {"issue_key": external.ISSUE, "run_id": run,
                "task_class": "technical_task", "stage": "waiting_takeover", "outcome": "in_progress",
                "facts": {"private": "do-not-expose", "jira_routing": {"issue_id": "90001"}},
                "history": [], "pending": None, "engineering_baseline": {"status": "resolving"},
                "task_repositories": {}, "terminal_proof": None, "archive_ref": None})
        result = self.select()
        self.assertEqual("conflict", result["status"])
        self.assertIsNone(result["station"])
        self.assertNotIn("do-not-expose", json.dumps(result))
        with self.assertRaisesRegex(ValueError, "原工位"):
            project_selection.require_owner(self.right, external.ISSUE, "90001")

    def test_pending_takeover_only_allows_its_original_task_and_operation(self):
        idle = self.select()["stations"][0]
        original = begin(self.left)
        row = self.select()["stations"][0]
        with self.session(idle, key="TAP-123"), self.assertRaisesRegex(ValueError, "未结操作"):
            self.claim()
        with self.session(row, operation_id="op-wrong-identity"), self.assertRaisesRegex(ValueError, "未结操作"):
            self.claim()
        with self.session(row):
            self.claim()
            self.assertEqual(original, begin(self.left))

    def test_queued_session_cannot_take_over_a_different_ticket_receipt(self):
        stale = self.select()["stations"][0]
        first = external.ExternalAcceptanceTests()
        first.base = self.left
        packet = first.backfill_packet()
        prepared = first.prepare(packet)
        owner = execution.status(self.left)
        with self.session(stale, key="TAP-123"), self.assertRaisesRegex(ValueError, "未结 Jira"):
            self.claim()
        row = self.select()["stations"][0]
        with self.session(row, operation_id="op-unrelated-write"), self.assertRaisesRegex(ValueError, "未结 Jira"):
            self.claim()
        self.assertEqual(owner, execution.status(self.left))
        with self.session(row):
            self.claim()
            packet["snapshot"]["issue"]["fields"].update(prepared["native_request"]["fields"])
            packet["snapshot"]["issue"]["fields"]["updated"] = external.time_ago()
            self.assertEqual("verified", jira_backfill.readback(self.left, external.ISSUE, packet)["status"])
            with self.assertRaisesRegex(ValueError, "已结清"):
                self.claim()
            with self.assertRaisesRegex(ValueError, "已结清"), task_store.task_state_lock(self.left):
                self.fail("旧补录会话不应重新占用空闲工位")
            self.assertEqual("unclaimed", execution.status(self.left)["status"])

    def test_retained_correction_is_bound_to_the_original_run_without_seizing_another_ticket(self):
        from workflow import station_cleanup
        operation = begin(self.left, "TAP-12", "12")
        previous = {"issue_key": external.ISSUE, "run_id": task_store.new_run_id(external.ISSUE)}
        old_id = "op-previous-correction"
        correction = station_cleanup.prepare_correction(self.left, previous, old_id, {
            "progress_correction": "仅保留方案", "decision_ref": "fixture:cleanup"})
        operation["retained_results"] = [{"operation_id": old_id, "run_id": previous["run_id"],
                                         "result": {"progress_correction": correction, "pending_external": True}}]
        station_operation.save(self.left, operation)
        receipt = {"site": correction["site"], "issue_key": external.ISSUE, "body": correction["body"],
                   "comment_id": "101", "source_ref": "fixture:exact-receipt"}
        row = self.select()["stations"][0]
        control = execution.status(self.left)
        for overrides in ({"run_id": "run-wrong"}, {"issue_key": "TAP-12"}):
            with self.session(row, **overrides), self.assertRaisesRegex(ValueError, "原清理更正"):
                station_cleanup.correction_readback(self.left, old_id, receipt)
        with self.session(row):
            with self.assertRaisesRegex(ValueError, "未结操作"):
                self.claim()
            saved = station_cleanup.correction_readback(self.left, old_id, receipt)
        self.assertEqual("saved", saved["progress_correction"])
        self.assertEqual(control, execution.status(self.left))
        self.assertEqual(operation["operation_id"], station_operation.read(self.left)["operation_id"])

    def test_finalizing_cleanup_is_discoverable_but_only_resumable_as_cleanup(self):
        from workflow import station_cleanup
        run = task_store.new_run_id(external.ISSUE)
        request = {"scope": "task"}
        with task_store.task_state_lock(self.left, ownership=False):
            old = station_operation.begin(self.left, "clean", "op-clean-finalize", 0, request, run)
            old["cleanup_result"] = {}
            # runtime 缺失，产生真实的解绑后收尾残留，exit_task 已清除。
            self.assertEqual("finalizing", station_cleanup.finish(self.left, old, execution.session_id())["phase"])
        data = self.select()
        self.assertEqual(("resume", str(self.left)), (data["status"], data["station"]))
        row = data["stations"][0]
        self.assertEqual(run, project_selection.session_target(row, external.ISSUE)["run_id"])
        with self.session(row, run_id="run-other"), self.assertRaisesRegex(ValueError, "未结操作"):
            self.claim()
        with self.session(row):
            self.claim()
            with self.assertRaisesRegex(ValueError, "原清理"):
                execution.require_target(self.left, external.ISSUE)
            (self.left / "runtime").mkdir()
            restored = station_cleanup.execute(self.left, None, run, 0, old["operation_id"], request)
            self.assertEqual("done", restored["status"])
            self.assertEqual("unclaimed", execution.status(self.left)["status"])
            with self.assertRaisesRegex(ValueError, "原运行"):
                self.claim()

    def test_backfill_and_merged_share_the_original_station_without_new_run(self):
        first, second = external.ExternalAcceptanceTests(), external.ExternalAcceptanceTests()
        first.base, second.base = self.left, self.right
        packet = first.backfill_packet()
        original = first.prepare(packet)
        self.assertEqual("intent", original["status"])
        self.assertIsNone(task_store.read_task(self.left))
        result = self.select()
        self.assertEqual(("resume", str(self.left)), (result["status"], result["station"]))
        self.assertEqual("backfill", result["stations"][0]["pending_writes"][0]["kind"])
        self.assertFalse(result["stations"][0]["available_for_takeover"])
        self.assertNotIn("fixture:pr", json.dumps(result))
        with self.assertRaisesRegex(ValueError, "原工位"):
            second.prepare(second.backfill_packet())
        merged = second.merged_packet()
        second.approve_merge_plan(merged)
        with self.assertRaisesRegex(ValueError, "原工位"):
            jira_backfill.prepare(self.right, external.ISSUE, merged, kind="merged")
        self.assertEqual("unclaimed", execution.status(self.right)["status"])
        self.assertFalse(jira_backfill.state_path(self.right).exists())
        with self.assertRaisesRegex(ValueError, "原工位"):
            begin(self.right)
        self.assertIsNone(jira_backfill.prepare(self.left, external.ISSUE, packet)["native_request"])
        packet["snapshot"]["issue"]["fields"].update(original["native_request"]["fields"])
        packet["snapshot"]["issue"]["fields"]["updated"] = external.time_ago()
        self.assertEqual("verified", jira_backfill.readback(self.left, external.ISSUE, packet)["status"])
        self.assertEqual("available", self.select()["status"])
        with self.assertRaisesRegex(ValueError, "刷新 Jira"):
            jira_backfill.prepare(self.right, external.ISSUE, merged, kind="merged")
        merged["snapshot"]["issue"]["fields"]["updated"] = external.time_ago(2)
        second.approve_merge_plan(merged)
        self.assertEqual("intent", jira_backfill.prepare(self.right, external.ISSUE, merged, kind="merged")["status"])
        self.assertEqual("merged", self.select()["stations"][1]["pending_writes"][0]["kind"])
        with self.assertRaisesRegex(ValueError, "原工位"):
            retry = first.backfill_packet()
            plan = jira_backfill.plan(self.left, external.ISSUE, retry)
            retry.update(operation_id="op-next-backfill", plan_digest=plan["digest"],
                         authorization=external.confirmation(plan["digest"]))
            jira_backfill.prepare(self.left, external.ISSUE, retry)

    def test_settled_merge_cannot_replay_a_stale_transition_at_another_station(self):
        first = external.ExternalAcceptanceTests()
        first.base = self.left
        packet = first.merged_packet()
        first.approve_merge_plan(packet)
        stale = copy.deepcopy(packet)
        jira_backfill.prepare(self.left, external.ISSUE, packet, kind="merged")
        packet["snapshot"]["issue"]["fields"].update(status={"id": "10055", "name": "Merged"},
                                                     updated=external.time_ago())
        jira_backfill.readback(self.left, external.ISSUE, packet, kind="merged")
        self.assertIsNone(jira_backfill.prepare(self.right, external.ISSUE, stale, kind="merged")["native_request"])
        stale["operation_id"] = "op-merged-delayed"
        with self.assertRaisesRegex(ValueError, "刷新 Jira"):
            jira_backfill.prepare(self.right, external.ISSUE, stale, kind="merged")
        self.assertFalse(jira_backfill.state_path(self.right).exists())
        self.assertEqual("unclaimed", execution.status(self.right)["status"])

    def test_assistance_comment_keeps_ownership_after_field_readback(self):
        first = external.ExternalAcceptanceTests()
        first.base = self.left
        packet = first.assistance_packet()
        first.assisted_fields(packet)
        row = self.select()["stations"][0]["pending_writes"][0]
        self.assertEqual(("backfill", "backfill-comment-prepare"), (row["kind"], row["next_step"]))
        jira_backfill.prepare_comment(self.left, external.ISSUE, packet)
        self.assertEqual("backfill-comment-readback", self.select()["stations"][0]["pending_writes"][0]["next_step"])
        with self.assertRaisesRegex(ValueError, "原工位"):
            begin(self.right)

    def test_settled_assistance_blocks_a_late_second_dispatch(self):
        first = external.ExternalAcceptanceTests()
        first.base = self.left
        packet = first.assistance_packet()
        stale = copy.deepcopy(packet)
        first.assisted_fields(packet)
        stale.update({name: packet[name] for name in ("plan_digest", "authorization", "operation_id")})
        with mock.patch.dict(os.environ, {execution.SESSION_ENV: "d" * 32}):
            with self.assertRaisesRegex(ValueError, "原工位"):
                jira_backfill.prepare(self.right, external.ISSUE, stale)
        request = jira_backfill.prepare_comment(self.left, external.ISSUE, packet)["native_request"]
        packet["snapshot"].update(comments_complete=True, source_ref="fixture:comment",
            comments=[{"id": "17", "author": {"accountId": "fixture-user"}, "body": request["rest_body"]["body"]}])
        receipt = jira_backfill.readback_comment(self.left, external.ISSUE, packet)
        with mock.patch.dict(os.environ, {execution.SESSION_ENV: "d" * 32}):
            self.assertEqual(dict(receipt, native_request=None),
                             jira_backfill.prepare(self.right, external.ISSUE, stale))
            stale["operation_id"] = "op-delayed-request"
            with self.assertRaisesRegex(ValueError, "刷新 Jira"):
                jira_backfill.prepare(self.right, external.ISSUE, stale)
            self.assertEqual("unclaimed", execution.status(self.right)["status"])
            self.assertFalse(jira_backfill.state_path(self.right).exists())
            # 后续有人清空该字段，原生新快照重新确认后可开始新一批。
            stale["snapshot"]["issue"]["fields"]["updated"] = external.time_ago(1)
            plan = jira_backfill.plan(self.right, external.ISSUE, stale)
            stale.update(plan_digest=plan["digest"], authorization=external.confirmation(plan["digest"]))
            self.assertEqual("intent", jira_backfill.prepare(self.right, external.ISSUE, stale)["status"])

    def test_plain_backfill_allows_a_new_append_only_after_observing_the_first(self):
        first = external.ExternalAcceptanceTests()
        first.base = self.left
        packet = first.backfill_packet()
        stale = copy.deepcopy(packet)
        original = first.prepare(packet)
        fields = packet["snapshot"]["issue"]["fields"]
        fields.update(original["native_request"]["fields"], updated=external.time_ago())
        jira_backfill.readback(self.left, external.ISSUE, packet)
        extra = {"text": "后续验证", "source_ref": "fixture:extra"}
        with mock.patch.dict(os.environ, {execution.SESSION_ENV: "d" * 32}):
            def append(document):
                document["facts"] = {"test_evidence": [extra]}
                plan = jira_backfill.plan(self.right, external.ISSUE, document)
                return jira_backfill.prepare(self.right, external.ISSUE, dict(document, plan_digest=plan["digest"],
                    operation_id="op-new-evidence", authorization=external.confirmation(plan["digest"])))
            for stamp in (stale["snapshot"]["issue"]["fields"]["updated"], external.time_ago(15), fields["updated"]):
                stale["snapshot"]["issue"]["fields"]["updated"] = stamp
                with self.assertRaisesRegex(ValueError, "刷新 Jira"):
                    append(stale)
            result = append(packet)["native_request"]["fields"][external.FIELD]
            self.assertEqual(fields[external.FIELD]["content"], result["content"][:-2])
            self.assertEqual(extra["text"], result["content"][-2]["content"][0]["text"])

    def test_different_project_and_site_cannot_be_selected_or_reserve_our_issue(self):
        other = self.product / "projects/other"
        shutil.copytree(self.product / "projects/tapdata", other)
        path = other / "profile.json"
        profile = json.loads(path.read_text())
        profile["jira"].update(site="https://other.invalid")
        path.write_text(json.dumps(profile))
        self.change(self.left, "station.json", project="other")
        begin(self.left)
        result = self.select()
        self.assertEqual(("available", str(self.right)), (result["status"], result["station"]))
        self.assertEqual([str(self.right)], [row["station"] for row in result["stations"]])
        self.assertEqual("running", begin(self.right, "TAP-7")["status"])

    def test_rejected_takeover_never_claims_idle_station(self):
        from workflow import station
        before = task_store.current_path(self.left).read_bytes()
        with self.assertRaisesRegex(ValueError, "不属于"):
            station.takeover(self.left, {"issue_key": "AO-339"}, "op-rejected-issue", 0)
        self.assertEqual(before, task_store.current_path(self.left).read_bytes())

    def test_failed_takeover_preserves_existing_control(self):
        begin(self.left)
        with task_store.task_state_lock(self.right, ownership=False):
            pass
        before = execution.status(self.right)
        with self.assertRaisesRegex(ValueError, "原工位"):
            begin(self.right, "TAP-1")
        self.assertEqual(before, execution.status(self.right))
        with mock.patch.object(station_operation, "save", side_effect=OSError("before")):
            with self.assertRaisesRegex(OSError, "before"):
                begin(self.right, "TAP-2", "2")
        self.assertEqual(before, execution.status(self.right))

    def test_failed_takeover_releases_only_when_intent_not_saved(self):
        save = station_operation.save

        def lost_response(*args):
            save(*args)
            raise OSError("after")

        with mock.patch.object(station_operation, "save", side_effect=OSError("before")):
            with self.assertRaisesRegex(OSError, "before"):
                begin(self.left)
        self.assertEqual("unclaimed", execution.status(self.left)["status"])
        with mock.patch.object(station_operation, "save", side_effect=lost_response):
            with self.assertRaisesRegex(OSError, "after"):
                begin(self.left)
        self.assertEqual("occupied", execution.status(self.left)["status"])
        original = station_operation.read(self.left)
        with mock.patch.dict(os.environ, {execution.SESSION_ENV: "d" * 32}):
            with self.assertRaisesRegex(ValueError, "执行接管"):
                begin(self.left)
        self.assertEqual(original, begin(self.left))

    def test_process_race_same_id_with_distinct_keys(self):
        ctx = multiprocessing.get_context("spawn")
        ready, answers = ctx.Barrier(2), ctx.Queue()
        workers = [ctx.Process(target=race, args=(station, issue, identity * 32, ready, answers))
                   for station, issue, identity in ((self.left, "TAP-1", "d"), (self.right, "TAP-2", "e"))]
        for worker in workers:
            worker.start()
        try:
            results = [answers.get(timeout=25) for _ in workers]
            self.assertEqual(1, results.count("created"), results)
            self.assertEqual(1, sum("原工位" in row for row in results), results)
            self.assertEqual(1, sum(station_operation.read(path) is not None for path in (self.left, self.right)))
            self.assertEqual(1, len(list((self.product / ".archive").iterdir())))
            free = next(path for path in (self.left, self.right) if station_operation.read(path) is None)
            self.assertEqual("unclaimed", execution.status(free)["status"])
            self.assertEqual(str(free), self.select("TAP-3")["station"])
            self.assertEqual("running", begin(free, "TAP-3", "3")["status"])
        finally:
            for worker in workers:
                worker.join(timeout=5)
                if worker.is_alive():
                    worker.kill()
                    worker.join()
            answers.close()


if __name__ == "__main__":
    unittest.main()

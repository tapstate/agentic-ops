#!/usr/bin/env python3
"""影响版本与 develop 优先的离线回归；所有 Git 远端均为临时本地仓库。"""
import copy
import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from workflow import external_sync, git_refs, issue_versions, repair_delivery, task, task_store
from projects.tapdata.scripts import affected_versions
from station_fixture import save_task as save_station_task, source_product


from station_fixture import task_state_snapshot

class IssueVersionsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="ao-versions-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        product = self.base / "product"
        shutil.copytree(ROOT / "projects/tapdata", product / "projects/tapdata")
        source_product(product)
        (self.base / ".agenticops").mkdir()
        (self.base / ".agenticops/station.json").write_text(json.dumps({"product_root": str(product), "project": "tapdata"}))
        self.task = {"issue_key": "TAP-123", "run_id": "run-0123456789ab", "task_class": "defect_fix",
                     "stage": "task_intake", "facts": {}, "repositories": [], "pending": None, "history": []}
        save_station_task(self.base, self.task)
        self.payload = {"issue": {"key": "TAP-123", "fields": {"versions": [
            {"id": "1", "name": "4.18.0"}, {"id": "2", "name": "release-v4.21.0"}]}},
            "source_ref": "fixture:jira/TAP-123", "develop": {"status": "present", "revision": "a" * 40, "source_ref": "fixture:source-analysis"}}
        self.payload["effective"] = {"execution_branch": "develop", "proof": {
            "actor": "fixture-user", "source": "user_message", "reference": "fixture:confirmation",
            "at": "2026-09-07T10:00:00+08:00"}}
        self.refs = {"develop": "a" * 40, "release-v4.18.0": "b" * 40, "release-v4.21.0": "c" * 40}

    def resolve(self, payload=None):
        with mock.patch.object(issue_versions, "remote_refs", return_value=self.refs):
            return issue_versions.resolve(self.base, self.task, payload or self.payload)

    def test_customer_impact_runs_first_unchanged_and_new_version_on_same_defect(self):
        from workflow import quality

        self.task["facts"][issue_versions.FACT] = self.resolve()
        self.task["facts"]["fix_plan"] = "fixture:confirmed-root-cause"
        self.task["stage"] = "implementation"
        save_station_task(self.base, self.task)
        current = task_store.read_task(self.base, self.task["issue_key"])
        url = quality.config(self.base, current)["pr_ready"]["customer_version_inventory"]
        snapshot = {"source_ref": "fixture:jira/TAP-123", "issue": {"key": "TAP-123", "fields": {
            "status": {"name": "In Progress"}, "versions": [{"id": "1", "name": "v4.21.0"}]}}}
        args = SimpleNamespace(inventory_input=self.base / "inventory.json", plan=None, plan_digest=None, command="plan")

        def observe(revision, extra=""):
            rows = ("客户名称,环境,使用状态,Jira 对照版本,登记月份\n"
                    '"Example, Inc",生产,在用,v4.21.0,2026-12\n'
                    "示例,QA,在用,v4.21.0,2026-12\n"
                    "示例,生产,在用,v4.24.0,2026-12\n"
                    "示例,QA,计划升级,v4.25.0,2026-12\n" + extra)
            end = 5 + bool(extra)
            args.inventory_input.write_text(json.dumps({"ok": True, "data": {
                "revision": revision, "actual_range": "A1:E%d" % end, "current_region": "A1:E%d" % end,
                "has_more": False, "annotated_csv": rows}}))

        def invoke(command, document):
            args.command = command
            task_now = task_store.read_task(self.base, "TAP-123")
            result, _ = affected_versions.run(args, self.base, task_now, url, document)
            if command == "plan":
                args.plan_digest = result["plan_digest"]
            return result

        observe(159)
        first = invoke("plan", {"snapshot": snapshot})
        self.assertEqual(first["needs_analysis"], ["v4.21.0", "v4.24.0"])
        self.assertEqual(first["versions"], 2)
        known = {"basis_ref": "fixture:root", "assessments": {
            "v4.21.0": {"status": "affected", "source_ref": "fixture:repro"},
            "v4.24.0": {"status": "unaffected", "source_ref": "fixture:fixed-in-release"},
        }}
        resolved = invoke("plan", dict(known, snapshot=snapshot))
        self.assertEqual(resolved["needs_analysis"], [])
        self.assertEqual(resolved["needs_jira_version_ids"], [])
        self.assertEqual(invoke("prepare", {"snapshot": snapshot})["status"], "unchanged")
        invoke("readback", {"snapshot": snapshot, "summary_ref": "fixture:jira/comment-1"})

        unchanged = invoke("plan", {"snapshot": snapshot})
        self.assertEqual((unchanged["needs_analysis"], unchanged["reused"]), ([], 2))
        self.assertFalse(unchanged["publish_comment"])
        self.assertEqual(unchanged["add_versions"], 0)

        observe(160, "新增客户,生产,在用,v4.26.0,2026-12\n")
        delta = invoke("plan", {"snapshot": snapshot})
        self.assertEqual((delta["needs_analysis"], delta["reused"]), (["v4.26.0"], 2))
        self.assertEqual(delta["new_versions"], ["v4.26.0"])
        new_observation = affected_versions.read_inventory(url, args.inventory_input)
        self.assertTrue(repair_delivery.customer_version_problems(
            self.base, current, url, affected_versions.ready_snapshot({}, new_observation)["customer_version_inventory"]))
        resolution = {"snapshot": snapshot, "jira_versions": [{"id": "26", "name": "v4.26.0"}],
                      "assessments": {"v4.26.0": {"status": "affected", "source_ref": "fixture:repro-26"}}}
        final = invoke("plan", resolution)
        self.assertEqual(final["needs_analysis"], [])
        with self.assertRaisesRegex(ValueError, "授权缺失"):
            invoke("prepare", {"snapshot": snapshot})
        with mock.patch.object(affected_versions, "require_write_plan"):
            intent = invoke("prepare", {"snapshot": snapshot})
        self.assertEqual(intent["native_request"]["fields"]["versions"], [{"id": "1"}, {"id": "26"}])
        self.assertNotIn("native_request", invoke("prepare", {"snapshot": snapshot}))
        snapshot["issue"]["fields"]["versions"].append({"id": "26", "name": "v4.26.0"})
        invoke("readback-fields", {"snapshot": snapshot, "operation_id": intent["operation_id"]})
        receipt = invoke("readback", {"snapshot": snapshot, "summary_ref": "fixture:jira/comment-2"})
        self.assertEqual(receipt["affected_version_ids"], ["1", "26"])
        self.assertEqual(repair_delivery.customer_version_problems(
            self.base, current, url, affected_versions.ready_snapshot({}, new_observation)["customer_version_inventory"]), [])
        self.assertNotIn("新增客户", Path(final["plan"]).read_text())

    def test_customer_impact_can_match_verified_release_source_without_guessing(self):
        from workflow import station_source

        repository = "tapdata/tapdata"
        self.task["repositories"] = [{"repository": repository}]
        contracts = self.base / "product/contracts"
        contracts.mkdir(exist_ok=True)
        shutil.copyfile(ROOT / "contracts/station-layout.json", contracts / "station-layout.json")
        root = station_source.repository_path(self.base, repository)
        root.mkdir(parents=True)
        def git(*args):
            return station_source.git(root, *args).stdout.strip()
        git("init", "-q")
        git("config", "user.name", "fixture")
        git("config", "user.email", "fixture@example.invalid")
        (root / "trigger.java").write_text("bad")
        git("add", "trigger.java")
        git("commit", "-qm", "reproduction")
        affected = git("rev-parse", "HEAD")
        (root / "unrelated.md").write_text("release note")
        git("add", "unrelated.md")
        git("commit", "-qm", "build")
        released = git("rev-parse", "HEAD")
        (root / "trigger.java").write_text("fixed")
        git("commit", "-qam", "fix")
        fixed = git("rev-parse", "HEAD")
        sources = {"repository": repository, "trigger_paths": ["trigger.java"], "references": [
            {"revision": affected, "status": "affected", "source_ref": "fixture:repro"},
            {"revision": fixed, "status": "unaffected", "source_ref": "fixture:fix-verified"},
        ], "releases": {
            "v1": {"revision": released, "source_ref": "fixture:build-1"},
            "v2": {"revision": fixed, "source_ref": "fixture:build-2"},
            "v3": {"revision": "1" * 40, "source_ref": "fixture:build-3"},
        }}
        results = affected_versions.evidence_for_releases(self.base, self.task, sources, ["v1", "v2", "v3"])
        self.assertEqual({version: row["status"] for version, row in results.items()},
                         {"v1": "affected", "v2": "unaffected"})

    def test_arbitrary_version_names_do_not_require_version_branches(self):
        self.payload["issue"]["fields"]["versions"] = [{"id": "1", "name": "v4.22"}]
        self.refs = {"develop": "a" * 40}
        result = self.resolve()
        self.assertEqual(result["versions"], [{"id": "1", "name": "v4.22"}])
        self.assertEqual(result["primary_branch"], "develop")
        self.assertNotIn("manual_merge", result)

    def test_local_correction_preserves_initial_observation_without_jira_id(self):
        self.payload["effective"]["versions"] = [{"name": "4.22.0"}]
        result = self.resolve()
        self.assertEqual(result["sync_status"], "pending")
        self.assertEqual(result["observed"]["issue"], self.payload["issue"])
        self.task["facts"][issue_versions.FACT] = result
        newer = copy.deepcopy(self.payload)
        newer["issue"]["fields"]["versions"] = [{"name": "externally changed"}]
        self.assertEqual(self.resolve(newer)["observed"], result["observed"])

    def test_confirmed_impact_is_due_at_implementation_and_clears_after_readback(self):
        self.task["facts"][issue_versions.FACT] = self.resolve()

        def has_impact_warning():
            return any(row["kind"] == "affected_versions"
                       for row in external_sync.warnings(self.base, self.task))

        self.task["stage"] = "design_review"
        self.assertFalse(has_impact_warning())
        self.task["stage"] = "implementation"
        self.assertTrue(has_impact_warning())
        pending = {"operation_id": "fixture-op", "run_id": "run-previous", "source_ref": "fixture:prior-write",
                   "fields": {"versions": [{"id": "1"}]}}
        with mock.patch.object(external_sync.jira_status, "pending_field_writes", return_value=[pending]):
            actions = external_sync.actions(self.base, self.task)["sync_actions"]
        action = next(row for row in actions if row["kind"] == "affected_versions")
        self.assertEqual("maintenance_handoff", action["next_action"])
        self.assertEqual([{key: pending[key] for key in ("run_id", "operation_id")}], action["operations"])
        receipt = repair_delivery.impact_receipt(self.task, {
            "issue": self.payload["issue"], "source_ref": "fixture:jira-readback",
            "summary_ref": "fixture:jira-comment", "affected_version_ids": ["1", "2"],
        })
        stored = task_store.read_task(self.base, self.task["issue_key"])
        stored["facts"] = self.task["facts"]
        stored["stage"] = "implementation"
        task_store.write_task(self.base, stored)
        external_sync.save_receipt(self.base, task_store.read_task(self.base, self.task["issue_key"]),
                                   "repair_impact", receipt)
        self.assertFalse(has_impact_warning())

    def test_execution_branch_requires_confirmation_and_real_git_ref(self):
        self.payload["effective"].pop("proof")
        with self.assertRaises(ValueError):
            self.resolve()
        self.setUp_payload_proof()
        self.payload["develop"]["status"] = "absent"
        self.payload["effective"]["execution_branch"] = "custom-fix-line"
        with self.assertRaisesRegex(ValueError, "不存在"):
            self.resolve()
        self.refs["custom-fix-line"] = "d" * 40
        self.assertEqual(self.resolve()["primary_branch"], "custom-fix-line")

    def setUp_payload_proof(self):
        self.payload["effective"]["proof"] = {"actor": "fixture-user", "source": "user_message",
            "reference": "fixture:confirmation", "at": "2026-09-07T10:00:00+08:00"}

    def test_missing_versions_can_be_supplied_locally_but_unknown_evidence_cannot(self):
        self.payload["issue"]["fields"]["versions"] = []
        with self.assertRaises(ValueError):
            self.resolve()
        self.payload["effective"]["versions"] = [{"name": "confirmed-version"}]
        self.assertEqual(self.resolve()["versions"], [{"name": "confirmed-version"}])
        self.payload["develop"]["status"] = "unknown"
        with self.assertRaises(ValueError):
            self.resolve()

    def test_network_failure_is_not_missing_branch(self):
        with mock.patch.object(git_refs.subprocess, "run", return_value=SimpleNamespace(returncode=128, stdout="", stderr="network failed")):
            with self.assertRaisesRegex(ValueError, "核验失败.*不能认定"):
                issue_versions.remote_refs("fixture:remote", {"develop"})

    def test_sequential_impact_and_line_receipts(self):
        from workflow import external_sync, jira_status, repair_delivery, station
        self.payload["develop"]["status"] = "absent"
        self.payload["effective"]["execution_branch"] = "release-v4.18.0"
        self.task["facts"][issue_versions.FACT] = self.resolve()
        save_station_task(self.base, self.task)
        self.assertTrue(repair_delivery.impact_problems(self.base, self.task))
        issue = {"key": "TAP-123", "fields": {"versions": [{"id": "1"}, {"id": "8"}], "fixVersions": []}}
        payload = {"issue": issue, "source_ref": "fixture:jira/readback", "summary_ref": "fixture:jira/comment/1",
                   "affected_version_ids": ["1"], "fix_version_ids": ["9"], "next_branch": "release-v4.21.0"}
        with self.assertRaisesRegex(ValueError, "版本 ID"):
            repair_delivery.impact_receipt(self.task, dict(payload, affected_version_ids=["v4.18.0"]))
        with self.assertRaisesRegex(ValueError, "未回读"):
            repair_delivery.impact_receipt(self.task, dict(payload, affected_version_ids=["2"]))
        impact = repair_delivery.impact_receipt(self.task, payload)
        external_sync.save_receipt(self.base, self.task, "repair_impact", impact)
        self.assertEqual([], repair_delivery.impact_problems(self.base, self.task, issue))
        self.assertTrue(repair_delivery.impact_problems(self.base, self.task, dict(issue, fields={"versions": []})))
        self.assertTrue(repair_delivery.impact_problems(
            self.base, self.task, dict(issue, fields={"versions": [{"id": "11"}]})))
        with mock.patch.object(station, "evaluate_completion", return_value={"ready": False, "problems": ["awaiting_merge"]}):
            with self.assertRaisesRegex(ValueError, "尚未验收并合并"):
                repair_delivery.line_receipt(self.base, self.task, payload)
        proof = {"deliveries": [{"pr": "1"}], "candidate_digest": "fixture"}
        completed = {"ready": True, "proof": proof, "problems": []}
        with mock.patch.object(station, "evaluate_completion", return_value=completed):
            with self.assertRaisesRegex(ValueError, "fixVersions 尚未回读"):
                repair_delivery.line_receipt(self.base, self.task, payload)
            issue["fields"]["fixVersions"].append({"id": "9"})
            with mock.patch.object(jira_status, "pending_field_writes", return_value=[{"fields": {"fixVersions": [{"id": "9"}]}}]):
                with self.assertRaisesRegex(ValueError, "原版本字段操作"):
                    repair_delivery.line_receipt(self.base, self.task, payload)
            line = repair_delivery.line_receipt(self.base, self.task, payload)
            external_sync.save_receipt(self.base, self.task, "repair_line", line)
            self.assertFalse(jira_status.delivery_ready(self.base, self.task, "merged", {"issue": issue})[0])
            self.assertIn("release-v4.21.0", repair_delivery.close_problems(self.base, self.task, proof)[0])
            line = repair_delivery.line_receipt(self.base, self.task, dict(payload, next_branch=None))
            external_sync.save_receipt(self.base, self.task, "repair_line", line)
            self.assertTrue(jira_status.delivery_ready(self.base, self.task, "merged", {"issue": issue})[0])
            self.assertTrue(repair_delivery.close_problems(self.base, self.task, dict(proof, candidate_digest="drift")))
            issue["fields"]["fixVersions"].clear()
            self.assertFalse(jira_status.delivery_ready(self.base, self.task, "merged", {"issue": issue})[0])

    def test_follow_up_plan_requires_the_verified_target(self):
        self.task["facts"]["handoff_resume"] = {"repair_line": {"next_branch": "release-v4.18.0"}}
        self.payload["develop"]["status"] = "absent"
        with self.assertRaisesRegex(ValueError, "下一条修复线"):
            self.resolve()
        self.payload["effective"]["execution_branch"] = "release-v4.18.0"
        self.assertEqual("release-v4.18.0", self.resolve()["primary_branch"])

    def test_follow_up_takeover_keeps_forward_jira_status_and_binds_archive(self):
        from station_fixture import ownership_snapshot
        from workflow import engineering_baseline, jira_ownership, task_handoff
        old_run = 'TAP-123-12345678'
        snapshot = ownership_snapshot(self.base, values={
            'customfield_10421': 'v1.0.0', 'customfield_10366': '2026-11-12T09:00:00+00:00',
            'customfield_10462': 'a' * 32, 'customfield_10365': old_run})
        fields = snapshot['issue']['fields']
        fields['status'] = {'name': 'Pull Request Submitted'}
        snapshot['previous_takeover'] = {
            'observed_fields': {k: fields[k] for k in ('customfield_10421', 'customfield_10366', 'customfield_10462', 'customfield_10365')},
            'evidence_ref': 'fixture:archive', 'decision_ref': 'fixture:decision', 'conflict_check_ref': 'fixture:clean'}
        target = 'release-v4.18.0'
        repo = 'tapdata/tapdata'
        packet = {'format': task_handoff.FORMAT, 'issue_key': 'TAP-123', 'task_class': 'defect_fix',
                  'repair_line': {'run_id': old_run, 'branch': 'develop', 'next_branch': target,
                                  'summary_ref': 'fixture:summary'},
                  'repositories': {repo: {'target_branch': 'develop', 'disposition': 'merged',
                      'delivery': {'repository': repo, 'pr': '1', 'target_branch': 'develop',
                                   'pr_head': 'a' * 40, 'candidate_head': 'a' * 40, 'merge_commit': 'b' * 40,
                                   'merged_at': '2026-11-12T09:00:00+00:00', 'readback_ref': 'fixture:merge'}}}}
        digest = engineering_baseline.digest(packet)
        snapshot['repair_handoff'] = {'packet': packet, 'readback': {
            'site': snapshot['site'], 'issue_key': 'TAP-123', 'comment_id': '1',
            'source_ref': 'fixture:archive', 'body': task_handoff.handoff_body(packet, digest)}}
        with mock.patch('workflow.execution.session_id', return_value='a' * 32):
            with self.assertRaisesRegex(ValueError, '不满足项目接管准入'):
                jira_ownership.preflight(self.base, 'TAP-123', snapshot, 'defect_fix')
            binding = task_handoff.takeover_binding(self.base, 'TAP-123', 'defect_fix', snapshot, target, {})
            self.assertEqual(digest, binding)
            self.assertEqual('123', jira_ownership.preflight(
                self.base, 'TAP-123', snapshot, 'defect_fix', binding)['issue_id'])
            fields['status'] = {'name': 'Merged'}
            with self.assertRaisesRegex(ValueError, '不满足项目接管准入'):
                jira_ownership.preflight(self.base, 'TAP-123', snapshot, 'defect_fix', binding)
        with self.assertRaisesRegex(ValueError, '目标分支不符'):
            task_handoff.takeover_binding(self.base, 'TAP-123', 'defect_fix', snapshot, 'develop', {})
        snapshot['repair_handoff']['readback']['body'] += '已变化'
        with self.assertRaisesRegex(ValueError, '正文不匹配'):
            task_handoff.takeover_binding(self.base, 'TAP-123', 'defect_fix', snapshot, target, {})
        self.task['facts']['required_repair_handoff'] = digest
        with self.assertRaisesRegex(ValueError, '先恢复'):
            self.resolve()

    def test_follow_up_preserves_first_line_fields_and_defers_fix_versions(self):
        from workflow import jira_collect, quality_write, station
        self.task["facts"]["handoff_resume"] = {"repair_line": {"next_branch": "release-v4.18.0"}}
        self.payload["develop"]["status"] = "absent"
        self.payload["effective"]["execution_branch"] = "release-v4.18.0"
        self.task["facts"][issue_versions.FACT] = self.resolve()
        save_station_task(self.base, self.task)
        snapshot = {"source_ref": "fixture:jira", "issue": {"key": "TAP-123", "fields": {
            "status": {"name": "Tests Passed"}, "fixVersions": [{"id": "3"}],
            "customfield_10092": "首轮方案", "customfield_10093": "首轮结果"}}}
        view = jira_collect.collect(self.base, self.task, "pr_review", snapshot)
        self.assertNotIn("customfield_10092", view["fields"])
        self.assertNotIn("customfield_10093", view["fields"])
        self.assertIn("fixVersions", view["future"])
        self.assertIsNone(quality_write.jira_field_body(self.base, self.task, "fix_details"))
        with self.assertRaisesRegex(ValueError, "保留首轮"):
            jira_collect.collect(self.base, self.task, "pr_review", snapshot, {"customfield_10093": "覆盖"})
        with mock.patch.object(station, "evaluate_completion", return_value={"ready": False, "problems": ["awaiting_merge"]}):
            with self.assertRaisesRegex(ValueError, "尚未验收并合并"):
                jira_collect.collect(self.base, self.task, "pr_review", snapshot, {"fixVersions": [{"id": "4"}]})
        with mock.patch.object(station, "evaluate_completion", return_value={
                "ready": True, "proof": {"deliveries": [{"pr": "1"}]}, "problems": []}):
            with self.assertRaisesRegex(ValueError, "保留已有"):
                jira_collect.collect(self.base, self.task, "pr_review", snapshot, {"fixVersions": [{"id": "4"}]})
            row = jira_collect.collect(self.base, self.task, "pr_review", snapshot,
                                       {"fixVersions": [{"id": "3"}, {"id": "4"}]})["fields"]["fixVersions"]
            self.assertTrue(row["valid_value"])

    def test_git_start_failure_is_not_missing_branch(self):
        with mock.patch.object(git_refs.subprocess, "run", side_effect=FileNotFoundError("missing git")):
            with self.assertRaisesRegex(ValueError, "核验失败.*不能认定"):
                issue_versions.remote_refs("fixture:remote", {"main"})

    def test_field_readback_clears_warning_without_changing_effective_facts(self):
        from workflow import external_sync, quality
        self.payload["effective"]["versions"] = [{"name": "4.22.0"}]
        plan = self.resolve()
        self.task["facts"] = {issue_versions.FACT: plan, "problem_version": "4.22.0"}
        save_station_task(self.base, self.task)
        before = copy.deepcopy(self.task)
        payload = {"fact_key": "problem_version", "expected_fact_digest": quality.digest("4.22.0"),
                   "jira_field": "versions", "issue": {"key": "TAP-123", "fields": {"versions": [{"id": "9", "name": "4.22.0"}]}},
                   "source_ref": "fixture:readback"}
        external_sync.record_readback(self.base, self.task, payload)
        self.assertEqual(self.task, before)
        self.assertFalse(any(w["kind"] == "affected_versions" for w in external_sync.warnings(self.base, self.task)))
        self.task["facts"]["problem_version"] = "4.23.0"
        with self.assertRaisesRegex(ValueError, "摘要不匹配"):
            external_sync.record_readback(self.base, self.task, payload)

    def test_snapshot_is_immutable_and_wrong_run_cannot_replace_it(self):
        path = self.base / "snapshot.json"
        path.write_text(json.dumps(self.payload))
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", expected_run_id=self.task["run_id"], input=str(path))
        with contextlib.redirect_stdout(io.StringIO()):
            task.cmd_snapshot(args)
            before = task_state_snapshot(self.base)
            path.write_text(json.dumps({"issue": {"key": "OTHER-1"}}))
            task.cmd_snapshot(args)
        self.assertEqual(task_state_snapshot(self.base), before)
        args.expected_run_id = "run-ffffffffffff"
        with self.assertRaises(ValueError):
            task.cmd_snapshot(args)
        with mock.patch.object(git_refs.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 30)):
            with self.assertRaisesRegex(ValueError, "超时"):
                issue_versions.remote_refs("fixture:remote", {"develop"})

    def test_command_rejects_wrong_run_and_force_record_then_gates_branch(self):
        path = self.base / "input.json"; path.write_text(json.dumps(self.payload))
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", expected_run_id=self.task["run_id"], input=str(path))
        with mock.patch.object(task.station_source, "inspect", return_value={}), \
                mock.patch.object(issue_versions, "remote_refs", return_value=self.refs), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(task.cmd_issue_versions(args), 0)
        current = task.load(self.base, "TAP-123")
        self.assertEqual(current["facts"]["problem_version"], "4.18.0、release-v4.21.0")
        self.assertEqual(issue_versions.problems(self.base, current), [])
        current["repositories"] = [{"repository": "tapdata/tapdata", "base_branch": "release-v4.18.0"}]
        self.assertTrue(issue_versions.problems(self.base, current))
        current["repositories"] = [{"repository": "tapdata/hazelcast", "base_branch": "release-v5.5.0"}]
        self.assertEqual(issue_versions.problems(self.base, current), [])
        for key in ("problem_version", issue_versions.FACT):
            with self.assertRaisesRegex(ValueError, "不允许 record"):
                task.cmd_record(SimpleNamespace(dir=self.base, issue_key="TAP-123", expected_run_id=self.task["run_id"],
                                                key=key, value="develop", force=True))
        args.expected_run_id = "run-ffffffffffff"
        with self.assertRaisesRegex(ValueError, "run 已变化"): task.cmd_issue_versions(args)
        current["run_id"] = args.expected_run_id
        self.assertTrue(issue_versions.problems(self.base, current))

    def test_actual_git_refs_not_checkout_or_tags(self):
        remote = self.base / "local-remote"
        subprocess.run(["git", "init", "-q", "-b", "develop", str(remote)], check=True)
        subprocess.run(["git", "-C", str(remote), "-c", "user.name=Test", "-c", "user.email=test@example.test",
                        "commit", "-qm", "fixture", "--allow-empty"], check=True)
        subprocess.run(["git", "-C", str(remote), "tag", "release-v4.18.0"], check=True)
        for branch in ("origin/topic", "refs/topic"):
            subprocess.run(["git", "-C", str(remote), "branch", branch], check=True)
        refs = issue_versions.remote_refs(str(remote), {"develop", "release-v4.18.0", "origin/topic", "refs/topic"})
        self.assertEqual(set(refs), {"develop", "origin/topic", "refs/topic"})
        self.assertEqual(len(refs["develop"]), 40)

    def test_initial_analysis_on_prepared_develop_does_not_require_reset(self):
        self.task["repositories"] = [{"repository": "tapdata/tapdata", "base_branch": "develop", "base_sha": "a" * 40}]
        save_station_task(self.base, self.task)
        path = self.base / "input.json"; path.write_text(json.dumps(self.payload))
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", expected_run_id=self.task["run_id"], input=str(path))
        with mock.patch.object(task.station_source, "inspect", return_value={}), \
                mock.patch.object(issue_versions, "remote_refs", return_value=self.refs), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(task.cmd_issue_versions(args), 0)
        with mock.patch.object(task.station_source, "inspect", return_value={}), \
                mock.patch.object(issue_versions, "remote_refs", return_value=self.refs), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(task.cmd_issue_versions(args), 0)

    def test_next_is_read_only_and_reports_real_blockers(self):
        previous = task_state_snapshot(self.base)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            task.cmd_next(SimpleNamespace(dir=self.base, issue_key="TAP-123"))
        report = json.loads(output.getvalue())
        self.assertFalse(report["advance_ready"])
        self.assertEqual(report["next_stage"], "design_review")
        self.assertTrue(any("影响版本" in b for b in report["blockers"]))
        self.assertEqual(task_state_snapshot(self.base), previous)

    def test_next_does_not_apply_defect_checkpoints_to_other_task_classes(self):
        self.task.update(task_class="technical_task", stage="implementation")
        task.save(self.base, self.task)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            task.cmd_next(SimpleNamespace(dir=self.base, issue_key="TAP-123"))
        report = json.loads(output.getvalue())
        self.assertEqual(report["checkpoints"], {})
        self.assertNotIn("Q2", report["guidance"])
        self.assertNotIn("Q3", report["guidance"])
        self.assertEqual(report["guidance_warnings"], [])

    def test_stage_guidance_is_task_scoped_and_does_not_change_readiness(self):
        self.task.update(task_class="technical_task", stage="implementation")
        task.save(self.base, self.task)
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123")
        def read_next():
            with contextlib.redirect_stdout(io.StringIO()) as output:
                task.cmd_next(args)
            return json.loads(output.getvalue())
        before = task_state_snapshot(self.base)
        original = read_next()
        path = self.base / "product/projects/tapdata/admission.json"
        spec = json.loads(path.read_text())
        spec["task_classes"]["technical_task"]["stage_guidance"] = {"implementation": "项目技术任务提示"}
        path.write_text(json.dumps(spec))
        configured = read_next()
        self.assertEqual(configured["guidance"], "项目技术任务提示")
        configured["guidance"] = original["guidance"]
        self.assertEqual(configured, original)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            task.cmd_status(args)
        self.assertIn("项目技术任务提示", output.getvalue())
        defect = dict(self.task, task_class="defect_fix")
        self.assertIn("Q3", task._next_guidance(self.base, defect)[0])
        for invalid in (None, [], {"unknown": "提示"}, {"implementation": " "}, {"implementation": 1}):
            with self.subTest(invalid=invalid):
                spec["task_classes"]["technical_task"]["stage_guidance"] = invalid
                path.write_text(json.dumps(spec))
                report = read_next()
                self.assertEqual(report["guidance"], original["guidance"])
                self.assertTrue(report["guidance_warnings"])
                report["guidance_warnings"] = []
                self.assertEqual(report, original)
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    task.cmd_status(args)
                self.assertIn("已使用通用指引", output.getvalue())
        self.assertEqual(task_state_snapshot(self.base), before)

    def test_stage_guidance_falls_back_when_project_config_unavailable(self):
        path = self.base / "product/projects/tapdata/admission.json"
        path.write_text("null")
        guidance, warnings = task._next_guidance(self.base, self.task)
        self.assertEqual(guidance, task.NEXT_GUIDE[self.task["stage"]])
        self.assertTrue(warnings)

    def test_stage_guidance_uses_current_station_project(self):
        product = self.base / "product"
        other = product / "projects/demo"
        other.mkdir()
        spec = json.loads((product / "projects/tapdata/admission.json").read_text())
        spec["task_classes"]["defect_fix"]["stage_guidance"] = {"task_intake": "另一个项目的接管提示"}
        (other / "admission.json").write_text(json.dumps(spec))
        binding_path = self.base / ".agenticops/station.json"
        binding = json.loads(binding_path.read_text())
        binding["project"] = "demo"
        binding_path.write_text(json.dumps(binding))
        self.assertEqual(task._next_guidance(self.base, self.task), ("另一个项目的接管提示", []))


if __name__ == "__main__":
    unittest.main(verbosity=2)

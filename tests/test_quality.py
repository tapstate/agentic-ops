#!/usr/bin/env python3
"""AO-126：质量决策、恢复及证据隔离的可执行验收；不写外部 Jira。"""
import copy
import contextlib
import io
import json
import multiprocessing
import os
import shutil
import shlex
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from workflow import authorization, ci, evidence, failures, issue_versions, pr_ready, quality, quality_contract, task, task_store
from station_fixture import product_cli, save_task as save_station_task, initialize_station, coordination_proof
from workflow import pr_body


def proof():
    return {"actor": "测试用户", "source": "user_message", "reference": "fixture:confirmation-1",
            "at": datetime.now(timezone.utc).isoformat()}


def it_plan_cases():
    return [{"id": "behavior", "change": "reuse", "reason": "已有断言覆盖目标行为",
             "baseline_ref": "fixture:verify.py@baseline"}]


def it_case_results(result="PASS"):
    return [{"id": "behavior", "status": "written", "case_ref": "fixture:verify.py@current",
             "result": result, "report_ref": "fixture:case-report"}]


def feature_review(criterion, repository, module, item):
    return {
        'integration_tests': [{'repository': repository, 'scope': module + ':value',
            'level': 'L1', 'framework_supported': True, 'framework_ref': 'fixture:framework-source', 'knowledge_ref': 'fixture:测试合同', 'rationale': '验证调用与返回边界',
            'cases': it_plan_cases(), 'case_strategy': '复用 verify.py 独立断言', 'execution_plan': '本地及模拟 CI 运行 verify.py，回读报告'}],
        'reference_implementations': [{'status': 'not_found', 'search_scope': [module],
            'source_revision': 'fixture:isolated-source', 'evidence_ref': 'fixture:search', 'difference': '新增目标行为'}],
        'acceptance_mapping': [{'criterion': criterion, 'behavior': '新增约定行为', 'repository': repository,
            'module': module, 'case_ids': [item], 'expected': criterion}],
        'scope_rationale': {'changes': [{'repository': repository, 'module': module, 'layer': 'local',
            'necessity': '在目标模块实现验收行为', 'impact': '仅夹具模块'}], 'non_changes': ['不修改公共引擎'], 'blocking_inputs': []},
        'delivery_dependencies': [{'repository': repository, 'depends_on': [], 'delivery': '本任务 PR',
            'test_relation': item, 'state': 'ready', 'source_ref': 'fixture:source'}],
        'environment_readiness': {'config_source': 'fixture:local', 'checks': [{'name': '测试环境',
            'source_ref': 'fixture:python', 'result': 'ready', 'detail': '独立临时目录'}], 'blocking_inputs': []},
        'verification_plan': {'commands': ['执行夹具断言'], 'scenarios': [criterion],
            'invalidation_conditions': ['实现或预期变化'], 'evidence_ref': 'fixture:verification-plan'}
    }


def concurrent_apply(base, run, revision, command, queue):
    try:
        quality.apply(base, "TAP-123", run, revision, command)
        queue.put("saved")
    except ValueError:
        queue.put("stale")


from station_fixture import task_state_snapshot, source_product

class QualityTests(unittest.TestCase):
    def test_cli_summary_preserves_decisions_and_payloads_without_context(self):
        report = quality.report(quality.load(self.base, self.task), quality.config(self.base, self.task),
                                quality.context(self.base, self.task), base=self.base, task=self.task)
        report['sync_actions'] = [{'native_request': {'fields': {'customfield_1': 'exact'}},
                                   'required_input': ['takeover_snapshot']}]
        before = copy.deepcopy(report)
        summary = quality.cli_report(report)
        self.assertNotIn('context', summary)
        self.assertEqual(report['sync_actions'], summary['sync_actions'])
        for key, checkpoint in report['checkpoints'].items():
            self.assertEqual(checkpoint['handoff'], summary['checkpoints'][key]['handoff'])
            self.assertEqual(checkpoint['problems'], summary['checkpoints'][key]['problems'])
        self.assertEqual(before, report)
        self.assertIs(report, quality.cli_report(report, full=True))
        self.assertLess(len(json.dumps(summary)), len(json.dumps(report)))

    def test_ci_confirmation_ignores_observation_history_but_binds_actual_run(self):
        latest = {"head": "a" * 40, "verdict": "success", "source": "fixture",
                  "ts": "first", "failing": [],
                  "checks": [{"name": "unit", "detailsUrl": "fixture:run/1", "conclusion": "SUCCESS"},
                             {"name": "integration", "conclusion": "SUCCESS"}]}
        state = {"repository": "tapdata/tapdata", "pr": "1", "run_id": "run-one",
                 "revision": 1, "history": [latest]}
        with mock.patch.object(ci, "current_states", return_value=[state]):
            original = quality.context(self.base, self.task)["repositories"]["tapdata/tapdata"]["ci_digest"]
            refreshed = copy.deepcopy(latest)
            refreshed["ts"] = "later"
            refreshed["checks"].reverse()
            state["history"].append(refreshed)
            state["revision"] = 2
            self.assertEqual(original, quality.context(self.base, self.task)["repositories"]["tapdata/tapdata"]["ci_digest"])
            for key, value in (("head", "b" * 40), ("verdict", "failure")):
                state["history"][-1] = dict(refreshed, **{key: value})
                self.assertNotEqual(original, quality.context(self.base, self.task)["repositories"]["tapdata/tapdata"]["ci_digest"])
            state["history"][-1] = copy.deepcopy(refreshed)
            state["history"][-1]["checks"][1]["detailsUrl"] = "fixture:run/2"
            self.assertNotEqual(original, quality.context(self.base, self.task)["repositories"]["tapdata/tapdata"]["ci_digest"])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ao-quality-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        product = self.base / "product"
        self.product = product
        source_product(product)
        shutil.copytree(ROOT / "projects" / "tapdata", product / "projects" / "tapdata")
        shutil.copytree(ROOT / "contracts", product / "contracts")
        for name in ("quality.json", "quality-feature.json"):
            path = product / "projects/tapdata" / name
            rules = json.loads(path.read_text())
            rules.pop("verification_checkpoints", None)
            rules.pop("verification_plan", None)  # 独立验证历史质量合同；新合同另有生产配置回归。
            rules["pr_ready"].pop("required_verification", None)
            path.write_text(json.dumps(rules))
        (self.base / ".agenticops").mkdir()
        (self.base / ".agenticops/station.json").write_text(json.dumps({"project": "tapdata", "product_root": str(product)}))
        self.task = {"issue_key": "TAP-123", "run_id": "run-0123456789ab", "task_class": "defect_fix",
                     "stage": "implementation", "facts": {"fix_plan": {
                         "format": "structured-v1",
                         "problem_statements": [{"id": "P1", "text": "夹具目标行为错误", "source_ref": "fixture:issue"}],
                         "evidence": [{"id": "F1", "source_ref": "fixture:source", "observation": "夹具可稳定验证当前行为"}],
                         "hypotheses": [{"id": "H1", "explains": ["P1"], "evidence_ids": ["F1"], "status": "confirmed", "falsifier": "针对性断言不再失败"}],
                         "blocking_inputs": [], "changes": [{"scope": "夹具实现", "hypothesis_ids": ["H1"]}],
                         "risks": ["仅夹具范围"], "rollback": "回退夹具改动", "test_links": []}}, "repositories": [
                         {"repository": "tapdata/tapdata", "approved_scope": "bug-fix"},
                         {"repository": "tapdata/tapdata-manager", "approved_scope": "bug-fix"}],
                     "pending": None, "history": []}
        self.save_task()


    def test_historical_task_continues_after_coordination_without_rewriting_history(self):
        from workflow import jira_coordination, station_context
        historical = json.loads((ROOT / 'tests/fixtures/task-upgrade.json').read_text())
        task_store.current_path(self.base).write_text(json.dumps(historical['task']))
        init = self.base / '.agenticops/init.json'
        original_init = json.loads(init.read_text())
        original_init['station_state_epoch'] = historical['source_epoch']
        init.write_text(json.dumps(original_init))
        self.task = task_store.read_task(self.base)
        path = quality.state_path(self.base, self.task)
        path.write_text(json.dumps(historical['quality']))
        # 采用真实当前项目要求，不沿用旧测试删减过的质量配置。
        for name in ('quality.json', 'quality-feature.json'):
            shutil.copy2(ROOT / 'projects/tapdata' / name, self.product / 'projects/tapdata' / name)
        before_task = copy.deepcopy(self.task)
        before_quality = path.read_bytes()
        self.assertEqual(33, station_context.require_epoch(self.base, self.product))
        self.assertEqual(historical['quality'], quality.load(self.base, self.task))
        command = copy.deepcopy(historical['quality']['events'][0]['command'])
        command['payload']['plan']['id'] = 'after-upgrade'
        revision = historical['quality']['revision']
        from workflow import jira_watermark
        state = jira_watermark.load_state(self.base, self.task)
        state['watermark'].pop('ownership', None)
        task_store._write_json_atomic(jira_watermark.state_path(self.base, self.task), state)
        with self.assertRaisesRegex(ValueError, '归属尚未核验'):
            quality.apply(self.base, self.task['issue_key'], self.task['run_id'], revision, command)
        self.assertEqual(before_quality, path.read_bytes())
        from station_fixture import ownership_snapshot
        from workflow import jira_watermark
        record = jira_watermark.status(self.base, self.task)
        supplied = ownership_snapshot(self.base, self.task['issue_key'], record['expected_fields'])
        self.assertEqual('verified', jira_watermark.complete(self.base, self.task['issue_key'], 'unknown', supplied)['outcome'])
        quality.apply(self.base, self.task['issue_key'], self.task['run_id'], revision, command)
        self.assertEqual(before_task, task_store.read_task(self.base))
        current = quality.load(self.base, self.task)
        self.assertEqual(historical['quality']['events'], current['events'][:-1])
        self.assertEqual(revision + 1, current['revision'])
        self.assertEqual(original_init, json.loads(init.read_text()))
        self.assertFalse(self.view()['checkpoints']['q4-acceptance']['reviewed'])

    def test_production_integration_plan_required_for_feature_and_defect(self):
        from workflow import verification
        for name, fact in (("quality.json", "fix_plan"), ("quality-feature.json", "implementation_plan")):
            rules = json.loads((ROOT / "projects/tapdata" / name).read_text())
            rows = [{"repository": repo["repository"], "scope": "module:behavior",
                     "level": "L1", "framework_supported": True, "framework_ref": "fixture:framework-source", "knowledge_ref": "fixture:wiki-path",
                     "rationale": "变更触及模块契约", "cases": it_plan_cases(), "case_strategy": "新增边界断言，复用正常路径",
                     "execution_plan": "本地定向、模块回归及 PR 报告核对"} for repo in self.task["repositories"]]
            ctx = quality.context(self.base, self.task)
            ctx["facts"][fact] = {"integration_tests": rows}
            with self.subTest(profile=name):
                self.assertEqual([], verification.plan_problems(rules, ctx))
                for field in rows[0]:
                    changed = copy.deepcopy(ctx)
                    del changed["facts"][fact]["integration_tests"][0][field]
                    self.assertTrue(verification.plan_problems(rules, changed), field)
                changed = copy.deepcopy(ctx)
                changed["facts"][fact]["integration_tests"].pop()
                self.assertTrue(verification.plan_problems(rules, changed))
                changed = copy.deepcopy(ctx)
                changed["facts"][fact]["integration_tests"].append(rows[0])
                self.assertTrue(verification.plan_problems(rules, changed))
        # 缺陷路径实际 Q2 也消费新合同，不能只依赖技能文字。
        self.task["facts"]["fix_plan"].pop("integration_tests", None)
        self.plan()
        self.select()
        path = self.product / "projects/tapdata/quality.json"
        rules = json.loads(path.read_text())
        rules["verification_plan"] = json.loads((ROOT / "projects/tapdata/quality.json").read_text())["verification_plan"]
        path.write_text(json.dumps(rules))
        self.assertTrue(any("integration_tests" in p for p in self.view()["checkpoints"]["q2-plan"]["problems"]))

    def test_quality_profiles_share_strict_project_json_reader(self):
        for name, task in (("quality.json", None), ("quality-feature.json", {"task_class": "feature_change"})):
            path = self.product / "projects/tapdata" / name
            original = path.read_text()
            for raw, message in ((original[:-1] + ',"schema_version":99,"schema_version":1}', "重复键"),
                                 ('[]', "顶层必须是对象")):
                with self.subTest(profile=name, raw=message):
                    path.write_text(raw)
                    with self.assertRaisesRegex(ValueError, message):
                        quality.config(self.base, task)
            path.write_text(original)
            self.assertEqual(1, quality.config(self.base, task)["schema_version"])

    def save_task(self):
        save_station_task(self.base, self.task)

    def test_archived_checkpoints_and_comment_replay_after_jar_removal(self):
        from workflow import verification, station_resources
        self.task['source_prepared'] = True
        self.save_task()
        revision = mock.patch.object(quality, 'git_revision', return_value='a' * 40)
        revision.start(); self.addCleanup(revision.stop)
        rules_path = self.product / 'projects/tapdata/quality.json'
        rules = json.loads(rules_path.read_text())
        rules['verification_checkpoints'] = {'q3-draft': ['local'], 'q4-acceptance': ['local']}
        rules_path.write_text(json.dumps(rules))
        self.plan(); self.select(); self.checkpoint('q1-intake'); self.checkpoint('q2-plan')
        self.execute()
        jar = self.base / 'verified.jar'
        jar.write_bytes(b'verified build')
        checksum = verification.file_hash(jar)
        ctx = quality.context(self.base, self.task)
        payloads = []
        for repo, binding in ctx['repositories'].items():
            payload = {'kind': 'local', 'repository': repo, 'target_revision': verification.versions(ctx)[repo],
                'source_ref': 'fixture:local', 'analysis_ref': 'fixture:analysis', 'case_review_ref': 'fixture:review',
                'case_version': 'v1', 'dependency_analysis_ref': 'fixture:dependency', 'required_scope': ['behavior'],
                'results': [{'scope': 'behavior', 'result': 'PASS', 'report_ref': 'fixture:report',
                    'tests': 1, 'failures': 0, 'errors': 0, 'skipped': 0}],
                'jars': [{'built_path': str(jar), 'consumed_path': str(jar), 'built_sha256': checksum,
                    'consumed_sha256': checksum, 'loaded_from': 'fixture:classpath'}]}
            self.apply('verification', payload); payloads.append(payload)
        self.automatic_checkpoint(); self.decide(); self.checkpoint('q4-acceptance')
        self.publish_checkpoint('q4-acceptance')
        state = quality.load(self.base, self.task)
        expected = quality.replay(state)
        original = quality.state_path(self.base, self.task).read_bytes()
        jar.unlink()
        with mock.patch.object(verification, 'file_hash', side_effect=AssertionError('历史不能读制品')), \
                mock.patch.object(quality, 'git_revision', side_effect=AssertionError('历史不能读 Git')), \
                mock.patch.object(quality.subprocess, 'run', side_effect=AssertionError('历史不能启动外部进程')):
            self.assertEqual(expected, quality.replay(state))
        self.assertEqual(state, quality.load(self.base, self.task))
        with mock.patch.object(quality, 'report', side_effect=AssertionError('清理不能读当前报告')), \
                mock.patch.object(quality, 'context', side_effect=AssertionError('清理不能读当前代码')):
            station_resources.verify_known_external(self.base, self.task)
        current = self.view()['checkpoints']['q4-acceptance']
        self.assertFalse(current['reviewed'])
        self.assertTrue(any('Jar' in p for p in current['problems']))
        with self.assertRaises((ValueError, OSError)):
            quality.apply(self.base, self.task['issue_key'], self.task['run_id'], state['revision'],
                {'action': 'verification', 'payload': payloads[0]})
        self.assertEqual(original, quality.state_path(self.base, self.task).read_bytes())
        corrupt = copy.deepcopy(state)
        next(e for e in corrupt['events'] if e['command']['action'] == 'auto_checkpoint')['command']['payload']['digest'] = '0' * 64
        with self.assertRaises(ValueError):
            quality.replay(corrupt)

    def view(self):
        return quality.report(quality.load(self.base, self.task), quality.config(self.base, self.task), quality.context(self.base, self.task), base=self.base, task=self.task)

    def feature_profile(self):
        """仅在夹具配置功能；生产功能准入与 Jira 接入由 AO-142 交付。"""
        self.plan()
        project = self.product / "projects/tapdata"
        admission_path = project / "admission.json"
        admission = json.loads(admission_path.read_text())
        feature = admission["task_classes"]["feature_change"]
        feature["quality_profile"] = "quality-feature.json"
        feature["optional_facts"].append({"key": "implementation_plan", "label": "实施方案"})
        admission_path.write_text(json.dumps(admission))
        rules = json.loads((project / "quality.json").read_text())
        rules.update(task_classes=["feature_change"], structured_fix_plan=False,
                     intake_fact_keys=["acceptance_criteria", "target_repo", "verification_method", "risk_level"],
                     plan_fact_keys=["implementation_plan", "scope_boundary"],
                     plan_contract={"fact_key": "implementation_plan", "required_fields": ["objective", "changes", "acceptance", "risks", "rollback"]})
        self.profile_path = project / "quality-feature.json"
        self.profile_path.write_text(json.dumps(rules))
        self.task.update(task_class="feature_change", stage="design_review", facts={
            "acceptance_criteria": "正常、边界和失败场景", "target_repo": "tapdata/tapdata",
            "verification_method": "运行模块测试", "risk_level": "T3", "scope_boundary": "目标模块",
            "implementation_plan": {"objective": "目标行为", "changes": ["新增行为"],
                                    "acceptance": ["目标断言"], "risks": ["兼容性"], "rollback": "回退改动"}})
        self.task["repositories"] = self.task["repositories"][:1]
        for repo in self.task["repositories"]:
            repo.update(authorized_endpoint="github.com/" + repo["repository"], base_branch="develop",
                        work_branch="feature/TAP-123", base_sha="a" * 40, verification_method="模块测试",
                        approved_scope="目标功能模块")
        self.save_task()

    def future_environment(self, version=2):
        self.feature_profile()
        rules = json.loads(self.profile_path.read_text())
        review = json.loads((ROOT / 'projects/tapdata/quality-feature.json').read_text())['plan_contract']['review']
        review.pop('environment_version', None)
        if version is not None:
            review['environment_version'] = version
        rules['plan_contract']['review'] = review
        self.profile_path.write_text(json.dumps(rules))
        plan = self.task['facts']['implementation_plan']
        plan.update(feature_review(self.task['facts']['acceptance_criteria'], 'tapdata/tapdata', '目标模块', 'case-a'))
        row = plan['environment_readiness']['checks'][0]
        row.update(result='missing', required_for='verification', item_ids=['case-a'],
                   detail='仅验收需要，研发负责在首轮执行前准备隔离服务；实现不依赖它')
        self.save_task()
        return row

    def test_future_environment_allows_implementation_not_unexecuted_acceptance(self):
        row = self.future_environment()
        self.select(); self.checkpoint('q1-intake'); self.checkpoint('q2-plan')
        original = quality.q2_digest(self.base, self.task)
        args = SimpleNamespace(dir=self.base, issue_key='TAP-123', expected_run_id=self.task['run_id'],
                               agent_id='fixture', plan_version='v1', ttl_hours=8)
        self.assertEqual(0, authorization.cmd_grant(args))
        self.assertEqual([], task._check_advance(self.task, 'implementation', self.base, task.admission(self.base)))
        with self.assertRaisesRegex(ValueError, '执行证据'):
            self.automatic_checkpoint()
        with self.assertRaises(ValueError):
            self.checkpoint('q4-acceptance')
        self.execute(result='NOT_RUN')
        with self.assertRaisesRegex(ValueError, 'NOT_RUN'):
            self.automatic_checkpoint()
        self.execute(execution_id='run-2')
        self.automatic_checkpoint()
        self.decide(evidence_id='run-2'); self.checkpoint('q4-acceptance')
        self.assertEqual('missing', row['result'])
        self.assertEqual(original, quality.q2_digest(self.base, self.task))
        row['required_for'] = 'implementation'
        row.pop('item_ids'); self.save_task()
        with self.assertRaises(ValueError):
            quality.q2_digest(self.base, self.task)
        self.assertTrue(task._check_advance(self.task, 'implementation', self.base, task.admission(self.base)))

    def test_future_environment_rejects_ambiguous_invalid_and_unselected_dependencies(self):
        row = self.future_environment()
        original = copy.deepcopy(row)
        self.assertTrue(any('尚未选择' in e for e in self.view()['checkpoints']['q2-plan']['problems']))
        self.select()
        cases = ({'required_for': 'unknown'}, {'required_for': None}, {'item_ids': []},
                 {'item_ids': ['absent']}, {'item_ids': ['case-a', 'case-a']}, {'item_ids': [None]},
                 {'required_for': 'implementation'}, {'result': 'unknown'})
        for change in cases:
            with self.subTest(change=change):
                row.clear(); row.update(original); row.update(change); self.save_task()
                self.assertTrue(self.view()['checkpoints']['q2-plan']['problems'])
        row.clear(); row.update(original); row.pop('required_for'); row.pop('item_ids'); self.save_task()
        self.assertTrue(any('环境缺项' in e for e in self.view()['checkpoints']['q2-plan']['problems']))
        row.clear(); row.update(original)
        self.task['facts']['implementation_plan']['environment_readiness']['blocking_inputs'] = ['运行权限尚未确认']
        self.save_task()
        self.assertTrue(any('待研发决定' in e for e in self.view()['checkpoints']['q2-plan']['problems']))
        self.task['facts']['implementation_plan']['environment_readiness']['blocking_inputs'] = []
        self.save_task()
        from workflow import plan_review
        rules, ctx = quality.config(self.base, self.task), quality.context(self.base, self.task)
        model = quality.replay(quality.load(self.base, self.task))
        for change in ({'checkpoint': 'q2-plan'}, {'checkpoint': 'absent'}, {'timing': 'before_fix'}):
            modified = copy.deepcopy(model); modified['items']['case-a']['plan'].update(change)
            self.assertTrue(plan_review.problems(self.task['facts']['implementation_plan'],
                rules['plan_contract']['review'], ctx, modified, rules))

    def test_environment_contract_preserves_legacy_replay_and_rejects_unknown_versions(self):
        row = self.future_environment(version=None)
        self.select(); self.checkpoint('q1-intake')
        with self.assertRaisesRegex(ValueError, '环境缺项'):
            self.checkpoint('q2-plan')
        row['result'] = 'ready'; self.save_task(); self.checkpoint('q2-plan')
        state = quality.load(self.base, self.task)
        original = copy.deepcopy(state)
        expected = quality.replay(state)
        rules = json.loads(self.profile_path.read_text())
        for version in (0, 3, '2', True):
            rules['plan_contract']['review']['environment_version'] = version
            self.profile_path.write_text(json.dumps(rules))
            with self.assertRaisesRegex(ValueError, '契约版本'):
                quality.config(self.base, self.task)
        rules['plan_contract']['review']['environment_version'] = 2
        self.profile_path.write_text(json.dumps(rules))
        self.assertEqual(expected, quality.replay(state))
        self.assertEqual(original, state)
        self.assertFalse(self.view()['checkpoints']['q2-plan']['reviewed'])

    def test_grant_rejects_invalid_expiry_without_overwriting_authorization(self):
        self.feature_profile()
        self.select(); self.checkpoint("q1-intake"); self.checkpoint("q2-plan")
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", expected_run_id=self.task["run_id"],
                               agent_id="fixture", plan_version="v1", ttl_hours=0.5)
        self.assertEqual(0, authorization.cmd_grant(args))
        path = task_store.authorization_path(self.base, "TAP-123")
        original = path.read_bytes()
        for ttl in (0, -1, float("nan"), float("inf"), 1e308, 1e-300):
            with self.subTest(ttl=ttl):
                args.ttl_hours = ttl
                with self.assertRaisesRegex(ValueError, "有限"):
                    authorization.cmd_grant(args)
                self.assertEqual(original, path.read_bytes())

    def test_feature_confirmation_grant_advance_and_drift(self):
        self.feature_profile()
        self.select(); self.checkpoint("q1-intake"); self.checkpoint("q2-plan")
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", expected_run_id=self.task["run_id"],
                               agent_id="fixture", plan_version="v1", ttl_hours=8)
        self.assertEqual(authorization.cmd_grant(args), 0)
        record = json.loads(task_store.authorization_path(self.base, "TAP-123").read_text())
        renewal = SimpleNamespace(**vars(args), expected_authorization_digest=authorization.record_digest(record),
                                  confirmed_by="fixture", confirmation_ref="fixture:renew")
        renewal.ttl_hours = 16
        self.assertEqual(authorization.cmd_renew(renewal), 0)
        spec = task.admission(self.base)
        self.assertEqual(task._check_advance(self.task, "implementation", self.base, spec), [])
        before = quality.q2_digest(self.base, self.task)
        self.task["facts"]["note"] = "仅展示备注"; self.save_task()
        self.assertEqual(quality.q2_digest(self.base, self.task), before)
        self.task["facts"]["implementation_plan"]["changes"] = ["扩大行为"]
        self.save_task()
        self.assertTrue(task._check_advance(self.task, "implementation", self.base, spec))
        with self.assertRaisesRegex(ValueError, "尚未有效确认"):
            quality.q2_digest(self.base, self.task)

    def test_configured_intake_checkpoint_authorization_and_drift(self):
        self.feature_profile()
        self.profile_path.write_text(self.profile_path.read_text().replace('"q1-intake"', '"intake"'))
        self.select()
        with self.assertRaisesRegex(ValueError, "尚未有效确认"):
            quality.q1_digest(self.base, self.task)
        self.checkpoint("intake"); self.checkpoint("q2-plan")
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", expected_run_id=self.task["run_id"],
                               agent_id="fixture", plan_version="v1", ttl_hours=8)
        self.assertEqual(authorization.cmd_grant(args), 0)
        record = json.loads(task_store.authorization_path(self.base, "TAP-123").read_text())
        self.assertEqual(record["approved_q1_digest"], self.view()["checkpoints"]["intake"]["digest"])
        self.assertEqual(task._check_advance(self.task, "implementation", self.base, task.admission(self.base)), [])
        self.task["facts"]["acceptance_criteria"] = "改变验收范围"
        self.save_task()
        with self.assertRaisesRegex(ValueError, "尚未有效确认"):
            quality.q1_digest(self.base, self.task)
        self.assertTrue(task._check_advance(self.task, "implementation", self.base, task.admission(self.base)))

    def test_configured_intake_keeps_manual_and_stage_requirements(self):
        self.feature_profile()
        rules = json.loads(self.profile_path.read_text().replace('"q1-intake"', '"intake"'))
        for change in ("automatic", "missing_stage", "same_as_selection"):
            with self.subTest(change=change):
                candidate = copy.deepcopy(rules)
                if change == "automatic":
                    candidate["checkpoints"][0]["confirmation"] = "automatic"
                elif change == "missing_stage":
                    candidate["stage_checkpoints"]["implementation"].remove("intake")
                else:
                    candidate["selection_checkpoint"] = "intake"
                self.profile_path.write_text(json.dumps(candidate))
                with self.assertRaisesRegex(ValueError, "人工决定|接管与方案确认"):
                    quality.config(self.base, self.task)

    def test_replan_invalidates_only_mapped_items_without_rewriting_executions(self):
        self.plan(key="case-a", repo="tapdata/tapdata")
        self.plan(key="case-b", repo="tapdata/tapdata-manager")
        for key in ("case-a", "case-b"):
            self.select(key); self.execute(key); self.decide(key)
        before = self.view()
        history = quality.state_path(self.base, self.task).read_bytes()
        self.task["replan"] = {"item_revisions": {"case-a": "new-scope-digest"}}
        self.save_task()
        after = self.view()
        self.assertFalse(after["items"]["case-a"]["selected"])
        self.assertFalse(after["items"]["case-a"]["decision_valid"])
        self.assertTrue(after["items"]["case-b"]["decision_valid"])
        self.assertEqual(before["items"]["case-a"]["executions"], after["items"]["case-a"]["executions"])
        self.assertEqual(history, quality.state_path(self.base, self.task).read_bytes())

    def test_intake_confirmation_ignores_later_withdrawal_evidence_scope(self):
        current_context = quality.context
        scope = {"execution_scope_revisions": {"case-a": "scope-one"}, "withdrawn_test_keys": ["TAP-T1"]}

        def context(base, task):
            return dict(current_context(base, task), **scope)

        with mock.patch.object(quality, "context", side_effect=context):
            self.checkpoint("q1-intake")
            before = self.view()["checkpoints"]["q1-intake"]
            self.assertTrue(before["reviewed"])
            scope["execution_scope_revisions"] = {"case-a": "scope-two"}
            scope["withdrawn_test_keys"] = []
            after = self.view()["checkpoints"]["q1-intake"]
        self.assertTrue(after["reviewed"])
        self.assertEqual(before["publication_snapshot"], after["publication_snapshot"])

    def test_withdrawn_quality_history_does_not_block_or_satisfy_active_checkpoints(self):
        from workflow import quality_write, source_sync
        main, optional = "tapdata/tapdata", "tapdata/tapdata-manager"
        revision, old_optional = "a" * 40, "b" * 40
        live = {main: revision, optional: old_optional}
        revisions = mock.patch.object(quality, "git_revision", side_effect=lambda path: live["/".join(path.parts[-2:])])
        revisions.start()
        self.addCleanup(revisions.stop)
        self.task["source_prepared"] = True
        self.task["replan"] = {"item_dependencies": {"case-a": [main, optional]}}
        self.save_task()
        rules_path = self.product / "projects/tapdata/quality.json"
        rules = json.loads(rules_path.read_text())
        checkpoints = ["q3-draft", "q4-acceptance", "q5-review", "q6-delivery"]
        rules["verification_checkpoints"] = {cp: ["source_sync"] for cp in checkpoints}
        rules_path.write_text(json.dumps(rules))
        self.plan(repo=main); self.plan("case-b", repo=optional)
        self.select()
        self.execute(execution_id="historical-independent", dependency_revisions={})
        self.execute(dependency_revisions=dict(live))
        local = {"kind": "local", "repository": main, "target_revision": revision,
                 "source_ref": "fixture:old-combination-report", "analysis_ref": "fixture:diff",
                 "case_review_ref": "fixture:assertion", "case_version": "test-v1",
                 "dependency_analysis_ref": "fixture:no-jars", "required_scope": ["old combination"],
                 "results": [{"scope": "old combination", "result": "PASS", "report_ref": "fixture:old-combination-report",
                              "tests": 1, "failures": 0, "errors": 0, "skipped": 0}]}
        self.apply("verification", local)
        for name in (main, optional):
            candidate = live[name]
            fake_sync = {"task_revision": candidate, "base_revision": revision,
                         "work_branch": "fix/fixture", "contains_source": True}
            with mock.patch.object(source_sync, "impact", return_value=fake_sync):
                self.apply("verification", {"kind": "source_sync", "repository": name, "target_revision": candidate,
                    "source_ref": "fixture:source", "source_branch": "develop", "source_revision": revision,
                    "before_merge_revision": candidate, "impact_analysis_ref": "fixture:analysis", "observed_at": proof()["at"],
                    "sync": fake_sync})
        live[optional] = revision
        before = self.view()
        for cp in checkpoints:
            self.assertTrue(any(optional in problem and "source_sync" in problem for problem in before["checkpoints"][cp]["problems"]))
        history = quality.state_path(self.base, self.task).read_bytes()
        current = task_store.read_task(self.base)
        current.pop("repositories")
        binding = current["task_repositories"].pop(optional)
        current["history"].append({"event": "replan", "decision_ref": "fixture:withdraw",
                                   "ts": proof()["at"],
                                   "request": {"impact": {"cross_repository_checks": {"case-a": []}}},
                                   "withdrawn": {optional: {"binding": binding, "pull_requests": []}}})
        current["replan"] = {"item_dependencies": {"case-a": []}, "item_revisions": {"case-a": "withdrawal"}}
        current["facts"]["fix_plan"]["test_links"] = current["facts"]["fix_plan"]["test_links"][:1]
        task_store.write_task(self.base, current)
        self.task = task_store.read_task(self.base)
        view = self.view()
        self.assertEqual([optional], view["withdrawn_repositories"])
        self.assertEqual({"case-a"}, set(view["items"]))
        self.assertEqual({main}, set(view["verification"]))
        for cp in checkpoints:
            self.assertFalse(any("source_sync" in problem for problem in view["checkpoints"][cp]["problems"]))
        self.assertEqual(history, quality.state_path(self.base, self.task).read_bytes())
        self.select()
        self.checkpoint("q1-intake"); self.checkpoint("q2-plan")
        self.execute(execution_id="reimported-prior-pass", observed_at="2026-01-01T00:00:00+00:00")
        with self.assertRaisesRegex(ValueError, "无当前提交上的首轮执行证据"):
            self.automatic_checkpoint()
        with self.assertRaisesRegex(ValueError, "最后一次执行"):
            self.decide(evidence_id="historical-independent")
        self.execute(execution_id="independent", executed_at=proof()["at"])
        self.assertTrue(self.automatic_checkpoint()["checkpoints"]["q3-draft"]["reviewed"])
        self.execute(execution_id="explicit-independent", dependency_revisions={}, executed_at=proof()["at"])
        self.execute(execution_id="stale-combination", result="FAIL", kind="assertion",
                     dependency_revisions={main: revision, optional: old_optional}, executed_at=proof()["at"])
        cp = "q3-draft"
        body = self.automatic_checkpoint()["checkpoints"][cp]["publication_body"]
        self.assertIn("fixture:report/explicit-independent", body)
        self.assertNotIn("fixture:report/stale-combination", body)

        quality_rules = quality.config(self.base, self.task)
        summary = evidence.build_summary(self.task, None, [], [], task.admission(self.base),
                                         quality_report=self.view(), quality_rules=quality_rules)
        self.assertIn("验证材料已失效", summary)
        self.assertNotIn("fixture:old-combination-report", summary)
        self.assertIn("fixture:report/explicit-independent", summary)
        self.assertNotIn("fixture:report/stale-combination", summary)
        details = quality_write.jira_field_body(self.base, self.task, "fix_details")
        self.assertIn("fixture:report/explicit-independent", details)
        self.assertNotIn("fixture:report/stale-combination", details)
        self.assertIn("已有验证 local：待核验或已失效", details)
        self.assertNotIn("fixture:old-combination-report", details)

        current_local = dict(local, source_ref="fixture:current-local", required_scope=["current"],
            results=[dict(local["results"][0], scope="current", result="FAIL", failures=1,
                          report_ref="fixture:current-local")])
        self.apply("verification", current_local)
        summary = evidence.build_summary(self.task, None, [], [], task.admission(self.base),
                                         quality_report=self.view(), quality_rules=quality_rules)
        self.assertIn("范围 current：FAIL", summary)
        self.assertIn("fixture:current-local", summary)
        details = quality_write.jira_field_body(self.base, self.task, "fix_details")
        self.assertIn("范围：current；原始结果：FAIL", details)
        self.assertIn("fixture:current-local", details)

        state = quality.load(self.base, self.task)
        rules, ctx = quality.config(self.base, self.task), quality.context(self.base, self.task)
        legacy = quality_write.checkpoint_body(quality.replay(state, ctx), cp, rules,
                                               dict(ctx, execution_evidence_version=1))
        self.assertIn("fixture:report/stale-combination", legacy)
        state["events"].append({"at": proof()["at"], "rules": rules, "context": ctx,
                                "command": {"action": "draft", "payload": {"id": "legacy", "checkpoint": cp, "body": legacy}}})
        state["revision"] += 1
        task_store._write_json_atomic(quality.state_path(self.base, self.task), state)
        old_draft = self.view()["publications"]["legacy"]
        self.assertEqual(legacy, old_draft["body"])
        self.assertFalse(old_draft["snapshot_current"])
        with self.assertRaisesRegex(ValueError, "草稿正文与当前检查点执行证据不符"):
            self.apply("confirm", {"id": "legacy", "digest": old_draft["digest"], "proof": proof()})
        self.apply("draft", {"id": "legacy", "checkpoint": cp, "body": body})
        self.assertEqual(body, quality.replay(quality.load(self.base, self.task))["publications"]["legacy"]["body"])
        self.decide(evidence_id="explicit-independent")
        for cp in checkpoints[1:]:
            self.assertTrue(self.checkpoint(cp)["checkpoints"][cp]["reviewed"])

    def test_replacement_item_can_use_id_of_withdrawn_repository_check(self):
        main, optional = "tapdata/tapdata", "tapdata/tapdata-manager"
        revision = "a" * 40
        revisions = mock.patch.object(quality, "git_revision", return_value=revision)
        revisions.start()
        self.addCleanup(revisions.stop)
        self.task["source_prepared"] = True
        self.task["replan"] = {"item_dependencies": {"case-a": [main, optional]}}
        self.save_task()
        retired_plan = self.plan(repo=optional)
        self.execute(dependency_revisions={main: revision, optional: revision})
        history = quality.load(self.base, self.task)["events"]
        current = task_store.read_task(self.base)
        current.pop("repositories")
        binding = current["task_repositories"].pop(optional)
        current["history"].append({"event": "replan", "decision_ref": "fixture:withdraw",
            "request": {"impact": {"items": ["case-a"]}},
            "withdrawn": {optional: {"binding": binding, "pull_requests": []}}})
        # 旧候选生成的撤回状态仍含退休检查项的跨仓依赖。
        current["replan"]["item_revisions"] = {"case-a": "withdrawal"}
        task_store.write_task(self.base, current)
        self.task = task_store.read_task(self.base)
        self.apply("item", {"plan": dict(retired_plan, repository=main), "reason": "改由当前仓独立验证"})
        self.select()
        self.checkpoint("q1-intake"); self.checkpoint("q2-plan")
        self.execute(execution_id="replacement")
        self.assertTrue(self.automatic_checkpoint()["checkpoints"]["q3-draft"]["reviewed"])
        self.decide(evidence_id="replacement")
        self.assertTrue(self.checkpoint("q4-acceptance")["checkpoints"]["q4-acceptance"]["reviewed"])
        self.assertEqual(history, quality.load(self.base, self.task)["events"][:len(history)])

    def test_withdrawal_updates_scope_of_impacted_independent_item(self):
        from workflow.quality_write import jira_field_body

        optional = "tapdata/tapdata-manager"
        self.plan()
        self.select()
        original = self.execute(execution_id="before-withdrawal")["items"]["case-a"]["executions"][-1]
        self.decide(evidence_id="before-withdrawal")
        self.assertIn("检查项处置：accept；确认有效", jira_field_body(self.base, self.task, "fix_details"))
        current = task_store.read_task(self.base)
        current.pop("repositories")
        binding = current["task_repositories"].pop(optional)
        current["history"].append({"event": "replan", "decision_ref": "fixture:withdraw", "ts": proof()["at"],
            "request": {"impact": {"items": ["case-a"]}},
            "withdrawn": {optional: {"binding": binding, "pull_requests": []}}})
        current["replan"] = {"item_revisions": {"case-a": "new-independent-scope"}}
        task_store.write_task(self.base, current)
        self.task = task_store.read_task(self.base)
        details = jira_field_body(self.base, self.task, "fix_details")
        self.assertIn("检查项处置：待核验；历史确认已失效", details)
        self.assertNotIn("检查项处置：accept", details)
        self.assertNotIn(original["source_ref"], details)
        self.select()
        self.checkpoint("q1-intake")
        self.checkpoint("q2-plan")
        self.execute(execution_id="reread-old-pass", source_ref=original["source_ref"])
        with self.assertRaisesRegex(ValueError, "无当前提交上的首轮执行证据"):
            self.automatic_checkpoint()
        self.execute(execution_id="known-old-pass", source_ref=original["source_ref"], executed_at=original["observed_at"])
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.execute(execution_id="future-pass", executed_at=future, observed_at=future)
        history = self.view()["items"]["case-a"]["executions"]
        self.assertFalse(any("scope_revision" in row for row in history))
        self.execute(execution_id="still-depends-on-withdrawn", executed_at=proof()["at"],
                     dependency_revisions={optional: "b" * 40})
        with self.assertRaisesRegex(ValueError, "无当前提交上的首轮执行证据"):
            self.automatic_checkpoint()
        self.execute(execution_id="after-withdrawal", executed_at=proof()["at"])
        self.assertTrue(self.automatic_checkpoint()["checkpoints"]["q3-draft"]["reviewed"])
        self.decide(evidence_id="after-withdrawal")
        self.assertTrue(self.checkpoint("q4-acceptance")["checkpoints"]["q4-acceptance"]["reviewed"])

    def test_withdrawn_execution_does_not_trigger_fix_details_collection(self):
        from workflow import jira_collect

        optional = "tapdata/tapdata-manager"
        plan = self.plan(repo=optional)
        self.execute()
        retained = dict(plan, id="current-case", repository="tapdata/tapdata")
        self.apply("item", {"plan": retained, "reason": "保留仓原有检查"})
        self.execute(key=retained["id"], execution_id="before-withdrawal")
        _, spec = jira_collect.config(self.base, self.task)
        field = spec["fields"]["fix_details"]["jira_id"]
        self.assertIn(field, {row.get("field") for row in jira_collect.field_sync_actions(self.base, self.task)})
        current = task_store.read_task(self.base)
        current.pop("repositories")
        binding = current["task_repositories"].pop(optional)
        current["history"].append({"event": "replan", "decision_ref": "fixture:withdraw", "ts": proof()["at"],
            "request": {"impact": {"items": [retained["id"]]}},
            "withdrawn": {optional: {"binding": binding, "pull_requests": []}}})
        current["replan"] = {"item_revisions": {retained["id"]: "withdrawal"}}
        task_store.write_task(self.base, current)
        self.task = task_store.read_task(self.base)
        self.assertNotIn(field, {row.get("field") for row in jira_collect.field_sync_actions(self.base, self.task)})
        self.execute(key=retained["id"], executed_at=proof()["at"])
        self.assertIn(field, {row.get("field") for row in jira_collect.field_sync_actions(self.base, self.task)})

    def test_validate_cli_is_station_independent_and_reports_safe_field_details(self):
        self.plan()
        self.execute(result="NOT_RUN")
        command = quality.load(self.base, self.task)["events"][-1]["command"]
        path = self.base / "input.json"
        path.write_text(json.dumps(command))
        missing_station = self.base / "does-not-exist"
        result = subprocess.run([sys.executable, str(ROOT / "workflow/quality.py"), "validate",
                                 "--dir", str(missing_station), "--input", str(path)], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertTrue(json.loads(result.stdout)["contract_valid"])
        self.assertFalse(missing_station.exists())
        command["payload"]["execution"]["raw_result"] = "secret-value-must-not-appear"
        with self.assertRaisesRegex(ValueError, r"\$\.payload\.execution\.raw_result.*允许") as caught:
            quality.validate_command(command)
        self.assertNotIn("secret-value-must-not-appear", str(caught.exception))
        command["payload"]["execution"]["raw_result"] = "NOT_RUN"
        command["payload"]["execution"]["nonexecution_reason"] = []
        with self.assertRaisesRegex(ValueError, "预期 string，实际 list"):
            quality.validate_command(command)
        with self.assertRaises(ValueError):
            quality.validate_command([command])

    def test_quality_input_diagnostics_and_readonly_validation(self):
        self.plan()
        before = quality.state_path(self.base, self.task).read_bytes()
        with self.assertRaisesRegex(ValueError, r"\$\.payload.*execution"):
            quality.validate_command({"action": "execute", "payload": {"item_id": "case-a"}})
        self.execute(result="NOT_RUN")
        state = quality.load(self.base, self.task)
        command = state["events"][-1]["command"]
        quality.validate_command(command)
        del command["payload"]["execution"]["nonexecution_reason"]
        with self.assertRaisesRegex(ValueError, "nonexecution_reason"):
            quality.validate_command(command)
        # 已保存的旧事件不按新增写入约束拒绝，历史内容保持原样。
        quality_contract.validate(command, "quality-action.schema.json")
        snapshot = quality.state_path(self.base, self.task).read_bytes()
        command["payload"]["execution"]["nonexecution_reason"] = "环境缺失"
        with self.assertRaisesRegex(ValueError, "expected=0 actual=2.*不是任务 revision"):
            quality.apply(self.base, "TAP-123", self.task["run_id"], 0, command)
        self.assertEqual(snapshot, quality.state_path(self.base, self.task).read_bytes())
        self.assertNotEqual(before, snapshot)

    def test_scope_amend_invalidates_q1_q2_and_publication_without_rewriting_log(self):
        self.feature_profile()
        self.select(); self.checkpoint("q1-intake"); self.checkpoint("q2-plan")
        self.publish_checkpoint("q2-plan")
        prior = self.view()
        state = quality.load(self.base, self.task)
        self.task["repositories"][0]["approved_scope"] = "新增删除对账"
        self.save_task()
        after = self.view()
        for checkpoint in ("q1-intake", "q2-plan"):
            self.assertFalse(after["checkpoints"][checkpoint]["reviewed"])
            self.assertNotEqual(prior["checkpoints"][checkpoint]["digest"], after["checkpoints"][checkpoint]["digest"])
        self.assertEqual(state, quality.load(self.base, self.task))
        self.assertTrue(prior["publications"]["q2-plan"]["snapshot_current"])
        self.assertFalse(after["publications"]["q2-plan"]["snapshot_current"])

    def test_persisted_verification_event_replays_original_scope(self):
        from workflow import verification
        self.feature_profile()
        ctx = quality.context(self.base, self.task)
        ctx["repositories"]["tapdata/tapdata"]["live_revision"] = "a" * 40
        with mock.patch.object(quality, "context", return_value=ctx):
            self.apply("verification", {"kind": "review", "repository": "tapdata/tapdata",
                "target_revision": "a" * 40, "source_ref": "fixture:review", "complete": True, "items": []})
        path = quality.state_path(self.base, self.task)
        original_bytes = path.read_bytes()
        state = quality.load(self.base, self.task)
        self.assertNotIn("bindings", state["events"][-1]["command"]["payload"])
        model = quality.replay(state)
        self.assertEqual([], verification.problems(model, ctx, ["review"]))
        changed = copy.deepcopy(ctx)
        changed["repositories"]["tapdata/tapdata"]["approved_scope"] = "expanded"
        self.assertTrue(verification.problems(model, changed, ["review"]))
        self.assertEqual(original_bytes, path.read_bytes())

    def test_feature_publication_is_stage_summary_and_plan_is_field_proposal(self):
        from workflow.quality_write import jira_field_body
        self.feature_profile(); self.select(); self.checkpoint("q1-intake")
        q1 = self.view()["checkpoints"]["q1-intake"]["publication_body"]
        self.assertNotIn("implementation_plan", q1)
        self.checkpoint("q2-plan")
        body = self.view()["checkpoints"]["q2-plan"]["publication_body"]
        self.assertNotIn("实施方案：写入", body)
        for raw in ('"changes":', 'implementation_plan', '目标断言', '新增行为'):
            self.assertNotIn(raw, body)
        proposal = jira_field_body(self.base, self.task, "issue_analysis")
        for value in ("目标行为", "新增行为", "目标断言", "兼容性", "回退改动", "目标模块"):
            self.assertIn(value, proposal)
        self.assertNotIn('"changes":', proposal)
        self.apply("draft", {"id": "feature-plan", "checkpoint": "q2-plan", "body": body})
        self.assertEqual(self.view()["publications"]["feature-plan"]["body"], body)
        with self.assertRaisesRegex(ValueError, "完整 publication_body"):
            self.apply("draft", {"id": "incomplete-plan", "checkpoint": "q2-plan", "body": body + "错误结论"})

    def test_delivery_summary_distinguishes_valid_decisions_and_stale_confirmation(self):
        from workflow.quality_write import jira_field_body
        self.plan(); self.select(); self.execute(); self.decide()
        for outcome, label in (("accept", "验收通过"), ("rework", "返工"),
                               ("defer", "延期"), ("accept_risk", "接受风险"),
                               ("not_applicable", "不适用")):
            with self.subTest(outcome=outcome):
                self.checkpoint("q4-acceptance", outcome=outcome,
                                follow_up="补齐边界验证", owner="研发",
                                deadline=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
                before = quality.state_path(self.base, self.task).read_bytes()
                body = jira_field_body(self.base, self.task, "fix_details")
                self.assertIn("验收处置：" + label, body)
                self.assertIn("当前处置依据", body)
                self.assertIn("fixture:report/run-1", body)
                self.assertIn("补齐边界验证", body)
                if outcome != "accept":
                    self.assertNotIn("验收处置：验收通过", body)
                self.assertEqual(before, quality.state_path(self.base, self.task).read_bytes())
        self.task["source_prepared"] = True
        self.save_task()
        with mock.patch.object(quality, "git_revision", return_value="b" * 40):
            body = jira_field_body(self.base, self.task, "fix_details")
        self.assertIn("验收处置：待核验", body)
        self.assertIn("历史或未确认依据", body)
        self.assertNotIn("当前处置依据", body)

    def test_delivery_summary_keeps_raw_failure_and_nonexecution(self):
        from workflow.quality_write import jira_field_body
        self.plan(); self.select()
        self.execute(result="FAIL", execution_id="failed")
        self.execute(result="NOT_RUN", execution_id="not-run")
        body = jira_field_body(self.base, self.task, "fix_details")
        self.assertIn("FAIL", body)
        self.assertIn("NOT_RUN", body)
        self.assertIn("未执行原因：夹具环境未就绪", body)
        self.assertNotIn("验收处置：验收通过", body)
        self.assertNotIn("根因已修复", body)

    def test_delivery_summary_later_ci_is_scoped_and_does_not_require_future_materials(self):
        from workflow import verification
        from workflow.quality_write import jira_field_body, delivery_summary
        self.task["source_prepared"] = True
        self.save_task()
        revision = mock.patch.object(quality, "git_revision", return_value="a" * 40)
        revision.start(); self.addCleanup(revision.stop)
        self.plan(); self.select(); self.execute(); self.decide(); self.checkpoint("q4-acceptance")
        before = jira_field_body(self.base, self.task, "fix_details")
        self.assertNotIn("缺少 ci", before)
        repo = "tapdata/tapdata"
        payload = {"kind": "ci", "repository": repo, "target_revision": "a" * 40,
                   "source_ref": "fixture:ci", "head_revision": "a" * 40,
                   "analysis_ref": "fixture:analysis", "case_review_ref": "fixture:cases",
                   "case_version": "v1", "dependency_analysis_ref": "fixture:dependencies",
                   "run_ref": "fixture:ci/run/1", "attempt": 1, "checkout_ref": "fixture:checkout",
                   "required_scope": ["metadata"], "results": [
                       {"scope": "metadata", "result": "PASS", "report_ref": "fixture:ci/report",
                        "tests": 1, "failures": 0, "errors": 0, "skipped": 0}]}
        self.apply("verification", payload)
        body = jira_field_body(self.base, self.task, "fix_details")
        self.assertIn("已有验证 ci：材料核对有效", body)
        self.assertIn("fixture:ci/report", body)
        self.assertNotIn("tapdata-manager 缺少 ci", body)
        self.assertNotIn("fixture:ci/report", body.split("仓库：tapdata/tapdata-manager")[1])
        rules, ctx = quality.config(self.base, self.task), quality.context(self.base, self.task)
        model = quality.replay(quality.load(self.base, self.task))
        changed = copy.deepcopy(ctx)
        changed["repositories"][repo]["live_revision"] = "b" * 40
        stale = delivery_summary(model, rules, changed)
        self.assertIn("已有验证 ci：待核验或已失效", stale)
        self.assertIn("原始结果：PASS", stale)
        self.assertIn("验收处置：待核验", stale)
        # 提取已有单份材料的检查不改变原阶段门禁：另一仓缺 CI 仍由原入口报告。
        self.assertTrue(any("tapdata-manager 缺少 ci" in p
                            for p in verification.problems(model, ctx, ["ci"], rules)))

    def test_delivery_summary_project_checkpoint_and_missing_mapping(self):
        from workflow.quality_write import delivery_summary, jira_field_body
        self.plan(); self.select(); self.execute(); self.decide(); self.checkpoint("q4-acceptance")
        rules, ctx = quality.config(self.base, self.task), quality.context(self.base, self.task)
        model = quality.replay(quality.load(self.base, self.task))
        rules["tests_passed"]["checkpoint"] = "project-acceptance"
        next(p for p in rules["checkpoints"] if p["id"] == "q4-acceptance")["id"] = "project-acceptance"
        model["items"]["case-a"]["plan"]["checkpoint"] = "project-acceptance"
        body = delivery_summary(model, rules, ctx)
        self.assertIn("检查点：project-acceptance", body)
        self.assertNotIn("检查点：q4-acceptance", body)
        rules.pop("tests_passed")
        body = delivery_summary(model, rules, ctx)
        self.assertIn("项目未明确适用验收检查点", body)
        self.assertNotIn("验收处置：验收通过", body)
        self.assertIsNone(jira_field_body(self.base, self.task, "unmapped_field"))

    def test_delivery_summary_does_not_change_original_publication_recovery(self):
        from workflow.quality_write import jira_field_body
        for status in ("intent", "unknown", "created"):
            with self.subTest(status=status):
                key = "old-" + status
                self.apply("draft", {"id": key, "body": "原版已确认正文 " + status})
                record = self.view()["publications"][key]
                self.apply("confirm", {"id": key, "digest": record["digest"], "proof": proof()})
                self.apply("prepare_write", {"id": key, "digest": record["digest"]})
                record = self.view()["publications"][key]
                if status != "intent":
                    receipt = {"id": key, "operation_id": record["operation_id"], "result": status}
                    if status == "created":
                        receipt["comment_id"] = "100"
                    self.apply("receipt", receipt)
                original = quality.state_path(self.base, self.task).read_bytes()
                self.assertIn("尚无验证材料", jira_field_body(self.base, self.task, "fix_details"))
                self.assertEqual(original, quality.state_path(self.base, self.task).read_bytes())
                self.apply("readback", {"id": key, "operation_id": record["operation_id"],
                           "site": record["site"], "issue_key": "TAP-123", "comment_id": "100",
                           "body": record["body"], "source_ref": "fixture:jira/100"})
                self.assertEqual("verified", self.view()["publications"][key]["status"])

    def test_delivery_summary_field_confirmation_is_not_evidence_freshness(self):
        from workflow import jira_collect
        # 复用最小项目配置，字段 ID 不依赖 TapData；真实 collect/confirm 不被 mock。
        path = self.product / "projects/tapdata/jira-transitions.json"
        config = json.loads(path.read_text())
        spec = config["task_classes"]["defect_fix"]
        field = dict(spec["fields"]["fix_details"], jira_id="customfield_example",
                     aliases=["Delivery Summary"])
        spec["fields"] = {"fix_details": field}
        spec["transitions"] = []
        path.write_text(json.dumps(config))
        snapshot = {"source_ref": "fixture:remote", "issue": {"key": "TAP-123", "fields": {
            "status": {"name": "In Progress"}, "assignee": {"accountId": "fixture-user"}}},
            "transitions": []}
        proposals = {"customfield_example": "人工保留：待验证；当前尚无结果。"}
        packet = jira_collect.collect(self.base, self.task, "acceptance", snapshot, proposals)
        old_digest = packet["fields"]["customfield_example"]["digest"]
        jira_collect.confirm(self.base, "TAP-123", self.task["run_id"], "acceptance", snapshot,
                             proposals, {"customfield_example": old_digest}, proof())
        original_suggestion = packet["fields"]["customfield_example"]["suggestions"]
        self.plan(); self.select(); self.execute()
        changed = jira_collect.collect(self.base, self.task, "acceptance", snapshot, proposals)
        self.assertEqual([], changed["confirmed"])
        self.assertIn("customfield_example", changed["pending"])
        self.assertNotEqual(original_suggestion, changed["fields"]["customfield_example"]["suggestions"])
        updated = {"customfield_example": "人工保留：当前首轮验证 PASS，仍待最终验收。"}
        changed = jira_collect.collect(self.base, self.task, "acceptance", snapshot, updated)
        self.assertNotEqual(old_digest, changed["fields"]["customfield_example"]["digest"])
        with self.assertRaisesRegex(ValueError, "字段值"):
            jira_collect.confirm(self.base, "TAP-123", self.task["run_id"], "acceptance", snapshot,
                                 updated, {"customfield_example": old_digest}, proof())
        spec["fields"] = {}
        path.write_text(json.dumps(config))
        self.assertEqual({}, jira_collect.collect(self.base, self.task, "acceptance", snapshot)["fields"])

    def test_delivery_summary_status_acceptance_and_automatic_observation(self):
        from workflow.quality_write import jira_field_body, delivery_summary
        self.rename_acceptance_checkpoint()
        self.taptest_plan(checkpoint="acceptance")
        self.apply("jira_status", {"snapshot": self.taptest_snapshot()})
        self.automatic_checkpoint()
        body = jira_field_body(self.base, self.task, "fix_details")
        self.assertIn("按关联 Test 状态接纳", body)
        self.assertIn("尚无本地执行记录", body)
        self.assertNotIn("验收处置：验收通过", body)
        self.assertIn("fixture:TAP-T1", body)
        # 自动检查点的 observed 保持事实记录；不捏造用户 accept。
        rules, ctx = quality.config(self.base, self.task), quality.context(self.base, self.task)
        model = quality.replay(quality.load(self.base, self.task))
        rules["tests_passed"]["checkpoint"] = "q3-draft"
        body = delivery_summary(model, rules, ctx)
        self.assertNotIn("验收处置：验收通过", body)

    def test_stage_comment_retains_exact_continuation_binding_without_claiming_push(self):
        from workflow.quality_write import stage_summary
        rules = quality.config(self.base, self.task)
        ctx = quality.context(self.base, self.task)
        binding = next(iter(ctx['repositories'].values()))
        binding.update(work_branch='owner/TAP-123-old-run', base_branch='develop',
                       base_sha='1' * 40, live_revision='2' * 40)
        view = {'handoff': {'title': '阶段总结'}, 'decision': None, 'due': [], 'digest': 'fixture'}
        body = stage_summary({'items': {}, 'verification': {}}, 'q1-intake', rules, ctx, view)
        for value in ('owner/TAP-123-old-run', 'develop', '1' * 40, '2' * 40):
            self.assertIn(value, body)
        self.assertIn('需原生回读核验', body)
        self.assertNotIn('已推送', body)
        binding.pop('base_sha'); binding['live_revision'] = 'worktree:' + '3' * 64
        body = stage_summary({'items': {}, 'verification': {}}, 'q1-intake', rules, ctx, view)
        self.assertIn('历史基线 待补齐', body)
        self.assertNotIn('历史基线 worktree:', body)

    def test_feature_record_input_and_configuration_drift(self):
        self.feature_profile()
        source = self.base / "plan.json"
        source.write_text(json.dumps(self.task["facts"]["implementation_plan"]))
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", expected_run_id=self.task["run_id"],
                               key="implementation_plan", input=str(source), value=None, force=False)
        self.assertEqual(task.cmd_record(args), 0)
        self.select(); self.checkpoint("q1-intake"); self.checkpoint("q2-plan")
        rules = json.loads(self.profile_path.read_text())
        rules["plan_contract"]["required_fields"].append("compatibility")
        self.profile_path.write_text(json.dumps(rules))
        with self.assertRaisesRegex(ValueError, "尚未有效确认"):
            quality.q2_digest(self.base, self.task)

    def test_feature_profile_invalid_path_and_json_are_diagnostic(self):
        self.feature_profile()
        path = self.product / "projects/tapdata/admission.json"
        spec = json.loads(path.read_text())
        for value in (None, "../quality.json", "", {}, "/tmp/quality.json"):
            spec["task_classes"]["feature_change"]["quality_profile"] = value
            path.write_text(json.dumps(spec))
            with self.assertRaises(ValueError):
                quality.config(self.base, self.task)
        spec["task_classes"]["feature_change"]["quality_profile"] = "quality-feature.json"
        path.write_text(json.dumps(spec))
        for value in ("{", "null", "{}", '{"schema_version":1,"checkpoints":null}'):
            self.profile_path.write_text(value)
            with self.assertRaises(ValueError):
                quality.config(self.base, self.task)

    def test_feature_contract_and_intake_cannot_be_empty(self):
        self.feature_profile(); self.select()
        self.task["facts"]["implementation_plan"]["acceptance"] = []
        self.save_task()
        with self.assertRaisesRegex(ValueError, "acceptance"):
            self.checkpoint("q2-plan")
        self.task["facts"]["implementation_plan"]["acceptance"] = ["目标断言"]
        self.task["facts"]["acceptance_criteria"] = ""
        self.save_task()
        self.assertTrue(quality.context(self.base, self.task)["missing_facts"])
        self.assertTrue(task._check_advance(self.task, "design_review", self.base, task.admission(self.base)))

    def test_task_profile_missing_mismatch_and_invalid_checks_fail_closed(self):
        self.feature_profile()
        original = self.profile_path.read_text()
        self.profile_path.unlink()
        with self.assertRaisesRegex(ValueError, "配置缺失"):
            quality.advance_problems(self.base, self.task, "implementation")
        for change in ({"task_classes": ["defect_fix"]}, {"plan_fact_keys": []},
                       {"stage_checkpoints": {"implementation": []}}, {"plan_contract": {}},
                       {"intake_fact_keys": ["target_repo"]}, {"plan_fact_keys": ["unknown_plan"]},
                       {"stage_checkpoints": {"implementation": ["q1-intake", "q2-plan"]}},
                       {"plan_contract": {"fact_key": "implementation_plan", "required_fields": []}}):
            with self.subTest(change=change):
                rules = json.loads(original); rules.update(change)
                self.profile_path.write_text(json.dumps(rules))
                with self.assertRaises(ValueError):
                    quality.q1_digest(self.base, self.task)

    def test_unmapped_feature_rejects_authorization_and_legacy_digest_unchanged(self):
        import hashlib
        old = hashlib.sha256(json.dumps(self.task["facts"]["fix_plan"], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        self.assertEqual(authorization.plan_digest(self.task, self.base), old)
        path = self.product / "projects/tapdata/admission.json"
        spec = json.loads(path.read_text())
        spec["task_classes"]["feature_change"].pop("quality_profile", None)
        path.write_text(json.dumps(spec))
        self.task["task_class"] = "feature_change"; self.save_task()
        with self.assertRaisesRegex(ValueError, "未配置"):
            quality.q1_digest(self.base, self.task)

    def test_feature_review_aggregates_mysql_view_scope_environment_and_reference_gaps(self):
        from workflow import plan_review
        spec = json.loads((ROOT / 'projects/tapdata/quality-feature.json').read_text())['plan_contract']['review']
        plan = feature_review('发现视图', 'tapdata/tapdata', 'mysql', 'view-case')
        ctx = {'facts': {'acceptance_criteria': ['发现视图', '读取视图']},
               'repositories': {'tapdata/tapdata': {}}}
        model = {'items': {'view-case': {'plan': {'timing': 'after_fix', 'repository': 'tapdata/tapdata'}}}}
        plan['scope_rationale']['changes'][0].update(layer='shared', necessity='')
        plan['delivery_dependencies'][0]['state'] = 'unresolved'
        plan['environment_readiness']['checks'][0]['result'] = 'missing'
        errors = plan_review.problems(plan, spec, ctx, model)
        for expected in ('necessity', '读取视图', '交付依赖', '环境缺项'):
            self.assertTrue(any(expected in error for error in errors), errors)
        malformed = copy.deepcopy(plan)
        malformed['acceptance_mapping'][0]['repository'] = []
        self.assertTrue(plan_review.problems(malformed, spec, ctx, model))
        # 独立 Git 夹具提供可解析同类源码；不预设必须修改引擎或 sql-core。
        repo = self.base / 'source/tapdata/tapdata'; repo.mkdir(parents=True)
        def git(*args):
            return subprocess.check_output(['git', '-C', str(repo), *args], stderr=subprocess.DEVNULL, text=True).strip()
        git('init'); git('config', 'user.name', 'Fixture'); git('config', 'user.email', 'fixture@example.com')
        git('remote', 'add', 'origin', 'https://github.com/tapdata/tapdata')
        (repo / 'mysql.py').write_text('def tables(): return []')
        git('add', '.'); git('commit', '-m', 'fixture reference')
        ctx['facts']['acceptance_criteria'] = '发现视图'
        plan = feature_review('发现视图', 'tapdata/tapdata', 'mysql', 'view-case')
        plan['reference_implementations'] = [{'status': 'found', 'repository': 'tapdata/tapdata',
            'path': 'mysql.py', 'source_revision': git('rev-parse', 'HEAD'), 'difference': '补充视图类型'}]
        runtime_task = {'facts': {'implementation_plan': plan},
                        'repositories': [{'repository': 'tapdata/tapdata', 'worktree': {'status': 'prepared'}}],
                        'engineering_baseline': {'repositories': {'tapdata/tapdata': {'origin': 'https://github.com/tapdata/tapdata'}}}}
        rules = {'selection_checkpoint': 'q2-plan', 'plan_contract': {'fact_key': 'implementation_plan', 'review': spec}}
        self.assertEqual([], plan_review.problems(plan, spec, ctx, model))
        with mock.patch.dict(os.environ, {'GIT_DIR': '/missing/foreign.git', 'GIT_WORK_TREE': '/missing', 'GIT_CONFIG_COUNT': 'invalid'}):
            self.assertEqual([], plan_review.problems(plan, spec, ctx, model))
            self.assertEqual([], plan_review.source_issues(self.base, runtime_task, rules))
        plan['reference_implementations'][0]['path'] = 'missing.py'
        self.assertEqual([], plan_review.problems(plan, spec, ctx, model))
        self.assertTrue(any('不能解析' in p['message'] for p in plan_review.source_issues(self.base, runtime_task, rules)))

    def test_plan_references_support_both_git_object_formats(self):
        from workflow import plan_review
        declaration = json.loads((ROOT / 'projects/tapdata/quality-feature.json').read_text())['plan_contract']['review']
        for object_format, length in (('sha1', 40), ('sha256', 64)):
            with self.subTest(object_format=object_format):
                name = 'owner/references-' + object_format
                repo = self.base / 'source' / name; repo.mkdir(parents=True)
                def git(*args):
                    return subprocess.check_output(['git', '-C', str(repo), *args], stderr=subprocess.DEVNULL, text=True).strip()
                git('init', '--object-format=' + object_format)
                git('remote', 'add', 'origin', 'https://github.com/' + name)
                git('config', 'user.name', 'Fixture'); git('config', 'user.email', 'fixture@example.invalid')
                (repo / 'module.py').write_text('value = 1\n')
                git('add', '.'); git('commit', '-qm', 'reference')
                revision = git('rev-parse', 'HEAD')
                self.assertEqual(length, len(revision))
                plan = feature_review('行为正确', name, 'module', 'case')
                reference = {'status': 'found', 'repository': name, 'path': 'module.py',
                             'source_revision': revision, 'difference': 'fixture'}
                plan['reference_implementations'] = [reference]
                ctx = {'facts': {'acceptance_criteria': '行为正确'},
                       'repositories': {name: {}}}
                model = {'items': {'case': {'plan': {'timing': 'after_fix', 'repository': name}}}}
                runtime_task = {'facts': {'implementation_plan': plan},
                                'repositories': [{'repository': name, 'worktree': {'status': 'prepared'}}],
                                'engineering_baseline': {'repositories': {name: {'origin': 'https://github.com/' + name}}}}
                rules = {'selection_checkpoint': 'q2-plan', 'plan_contract': {'fact_key': 'implementation_plan', 'review': declaration}}
                self.assertEqual([], plan_review.problems(plan, declaration, ctx, model))
                self.assertEqual([], plan_review.source_issues(self.base, runtime_task, rules))
                for invalid in (revision[:12], 'g' * length, revision + '^', '0' * length):
                    reference['source_revision'] = invalid
                    self.assertTrue(plan_review.source_issues(self.base, runtime_task, rules), invalid)
                reference['source_revision'] = revision
                reference['path'] = 'missing.py'
                self.assertTrue(plan_review.source_issues(self.base, runtime_task, rules))

    def test_review_packet_combines_q2_and_jira_without_writing(self):
        self.feature_profile()
        snapshot = {'source_ref': 'fixture:jira-read', 'issue': {'key': 'TAP-123',
            'fields': {'status': {'name': 'Analyzed'}}}, 'transitions': []}
        before = {str(p): p.read_bytes() for p in self.base.rglob('*') if p.is_file()}
        result = quality.review_packet(self.base, self.task, snapshot)
        self.assertEqual('q2-plan', result['checkpoint']['id'])
        self.assertIn('future', result['jira'])
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.base.rglob('*') if p.is_file()})

    def test_tapdata_feature_project_contract_and_manual_verification(self):
        local_head = mock.patch.object(pr_ready, "local_head", return_value="a" * 40)
        local_head.start(); self.addCleanup(local_head.stop)
        """AO-142：读取实际 Project 配置，不在测试中生成替代功能规则。"""
        self.task.update(task_class="feature_change", stage="design_review", facts={
            "acceptance_criteria": "正常和失败场景符合约定", "target_repo": "tapdata/tapdata",
            "verification_method": "模块集成测试", "risk_level": "T3", "scope_boundary": "目标模块",
            "implementation_plan": {"objective": "新增目标行为", "changes": ["修改目标模块"],
                                    "acceptance": ["case-a 验证约定行为"], "risks": ["边界输入"],
                                    "rollback": "回退目标改动"}})
        self.task["facts"]["implementation_plan"].update(feature_review("正常和失败场景符合约定", "tapdata/tapdata", "目标模块", "case-a"))
        self.task["repositories"] = self.task["repositories"][:1]
        self.task["repositories"][0].update(authorized_endpoint="github.com/tapdata/tapdata",
            base_branch="develop", work_branch="feature/TAP-123", base_sha="a" * 40,
            verification_method="模块集成测试")
        self.save_task()
        rules = quality.config(self.base, self.task)
        self.assertEqual(rules["plan_contract"]["fact_key"], "implementation_plan")
        self.assertFalse(rules["structured_fix_plan"])
        self.assertFalse(rules["pr_ready"]["require_linked_test_tasks"])
        self.assertIn("feature_change", quality.project_rules.load_profile(station=self.base)
                         ["jira"]["status_sync"]["task_classes"])
        self.apply("item", {"plan": {"id": "case-a", "checkpoint": "q4-acceptance",
            "timing": "after_fix", "case_ref": "src/test/FeatureTest.java#behavior", "case_version": "test-v1",
            "case_status": "existing", "method": "integration", "repository": "tapdata/tapdata",
            "target_revision": "a" * 40, "criterion": "约定行为", "steps": "执行目标模块测试",
            "expected_result": "PASS", "scope": "目标模块"}, "reason": "功能验收对应工程用例"})
        self.select(); self.checkpoint("q1-intake")
        plan = self.task["facts"]["implementation_plan"]
        rollback = plan.pop("rollback"); self.save_task()
        with self.assertRaisesRegex(ValueError, "rollback"):
            self.checkpoint("q2-plan")
        plan["rollback"] = rollback; self.save_task(); self.checkpoint("q2-plan")
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", expected_run_id=self.task["run_id"],
                               agent_id="fixture", plan_version="v1", ttl_hours=8)
        self.assertEqual(authorization.cmd_grant(args), 0)
        self.assertEqual(task._check_advance(self.task, "implementation", self.base, task.admission(self.base)), [])
        body = self.view()["checkpoints"]["q2-plan"]["publication_body"]
        self.assertNotIn("实施方案：写入", body)
        self.assertNotIn(json.dumps(plan, ensure_ascii=False, sort_keys=True), body)
        self.assertNotIn("fix_plan", self.task["facts"])
        self.execute(result="FAIL", kind="assertion")
        with self.assertRaisesRegex(ValueError, "未满足预期"):
            self.automatic_checkpoint()
        self.execute(execution_id="run-2"); self.automatic_checkpoint()
        self.decide(evidence_id="run-2"); self.checkpoint("q4-acceptance")
        self.assertEqual(quality.advance_problems(self.base, self.task, "ci_validation"), [])
        self.task["stage"] = "ci_validation"
        self.task["repositories"][0].update(pull_request="1", worktree={"final_revision": "a" * 40})
        self.save_task()
        jira_input = self.base / "feature-jira.json"
        jira_input.write_text(json.dumps({"source_ref": "fixture:jira/TAP-123",
            "issue": {"key": "TAP-123", "fields": {"issuelinks": []}}}))
        missing_ci = pr_ready.check(self.base, "TAP-123", jira_input)
        self.assertTrue(missing_ci["checks"]["linked_test_tasks"]["passed"])
        self.assertFalse(missing_ci["preflight_ready"])
        self.assertFalse(missing_ci["checks"]["pr_checks"]["passed"])
        checks = ci.load_state(self.base, "TAP-123", "1", "tapdata/tapdata")
        checks["history"].append({"head": "a" * 40, "verdict": "success"})
        ci.save_state(self.base, "TAP-123", "1", checks)
        self.automatic_checkpoint(); self.decide(evidence_id="run-2"); self.checkpoint("q4-acceptance")
        ready = pr_ready.check(self.base, "TAP-123", jira_input)
        self.assertTrue(ready["preflight_ready"], ready)
        self.assertTrue(ready["jira_status_todos"])
        plan["changes"] = ["改变功能范围"]; self.save_task()
        self.assertTrue(task._check_advance(self.task, "implementation", self.base, task.admission(self.base)))
        self.assertFalse(pr_ready.check(self.base, "TAP-123", jira_input)["preflight_ready"])

    def apply(self, action, payload):
        return quality.apply(self.base, "TAP-123", self.task["run_id"], self.view()["revision"],
                             {"action": action, "payload": payload})

    def plan(self, key="case-a", method="integration", before=False, repo="tapdata/tapdata", case_status="existing", checkpoint=None):
        plan = {"id": key, "checkpoint": checkpoint or ("q2-plan" if before else "q4-acceptance"),
                "timing": "before_fix" if before else "after_fix", "case_ref": "case:" + key,
                "case_version": "test-v1", "case_status": case_status, "method": method,
                "repository": repo, "target_revision": "a" * 40, "criterion": "目标行为符合预期",
                "steps": "启动测试服务，执行目标操作，检查日志和返回结果",
                "expected_result": "FAIL" if before else "PASS", "scope": "目标故障路径"}
        self.apply("item", {"plan": plan, "reason": "已有覆盖，建议复用"})
        if not before:
            self.task["facts"]["fix_plan"]["test_links"] = [
                {"item_id": item_key, "case_status": item["plan"]["case_status"],
                 **({"source_ref": "fixture:jira/" + item["plan"]["case_ref"]}
                    if item["plan"]["case_status"] == "existing" else {"owner": "fixture-tester"})}
                for item_key, item in quality.replay(quality.load(self.base, self.task))["items"].items()
                if item["plan"]["timing"] == "after_fix"
            ]
            self.save_task()
        return plan

    def test_q2_blocks_missing_input_and_unproven_problem(self):
        self.plan(); self.select()
        self.task["facts"]["fix_plan"]["blocking_inputs"] = [{"request": "提供启动日志", "owner": "研发"}]
        self.save_task()
        with self.assertRaisesRegex(ValueError, "关键输入"):
            self.checkpoint("q2-plan")
        self.task["facts"]["fix_plan"]["blocking_inputs"] = []
        self.task["facts"]["fix_plan"]["hypotheses"][0]["status"] = "hypothesis"
        self.save_task()
        with self.assertRaisesRegex(ValueError, "尚无已证实根因"):
            self.checkpoint("q2-plan")

    def test_defect_confirmation_failure_retest_and_same_version_resume(self):
        local_head = mock.patch.object(pr_ready, "local_head", return_value="a" * 40)
        local_head.start(); self.addCleanup(local_head.stop)
        """AO-143：真实质量/授权入口衔接，不模拟检查通过或访问外部服务。"""
        self.task["stage"] = "design_review"
        self.task["repositories"] = self.task["repositories"][:1]
        self.task["repositories"][0].update(
            authorized_endpoint="github.com/tapdata/tapdata", base_branch="develop",
            work_branch="fix/TAP-123", base_sha="a" * 40,
            verification_method="夹具集成测试")
        version_input = {"issue": {"key": "TAP-123", "fields": {"versions": [{"name": "fixture-version"}]}},
                         "source_ref": "fixture:jira/TAP-123",
                         "develop": {"status": "present", "revision": "a" * 40, "source_ref": "fixture:analysis"},
                         "effective": {"execution_branch": "develop", "proof": proof()}}
        # 仅替换远端读取；版本解析、检查点与授权判定均使用产品实现。
        with mock.patch.object(issue_versions, "remote_refs", return_value={"develop": "a" * 40}):
            self.task["facts"][issue_versions.FACT] = issue_versions.resolve(self.base, self.task, version_input)
        self.save_task()
        plan = self.plan(method="manual")
        self.apply("item", {"plan": dict(plan, case_ref="TAP-T1"), "reason": "绑定夹具 Jira Test"})
        self.select(); self.checkpoint("q1-intake")
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", expected_run_id=self.task["run_id"],
                               expected_stage="design_review", note="fixture:AO-143",
                               agent_id="fixture", plan_version="v1", ttl_hours=8)
        self.assertEqual(task.cmd_advance(args), 3)
        self.checkpoint("q2-plan")
        self.assertEqual(authorization.cmd_grant(args), 0)
        self.assertEqual(task.cmd_advance(args), 0)
        self.task = task.load(self.base, "TAP-123")
        self.assertEqual(self.task["stage"], "implementation")
        self.assertNotIn("implementation_plan", self.task["facts"])

        # 新进程从磁盘恢复，而非沿用当前 Python 对象中的检查点状态。
        resumed = subprocess.run(
            [sys.executable, "-c", "import sys; from workflow import task, quality; "
             "t=task.load(sys.argv[1], 'TAP-123'); "
             "assert t['stage']=='implementation'; quality.q2_digest(sys.argv[1], t)", str(self.base)],
            cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        args.expected_stage = "implementation"
        self.execute(result="FAIL", kind="assertion", origin="manual")
        with self.assertRaisesRegex(ValueError, "未满足预期 PASS"):
            self.automatic_checkpoint()
        self.assertEqual(task.cmd_advance(args), 3)
        self.execute(execution_id="run-2", origin="manual")
        self.automatic_checkpoint()
        # 新 run 在 PR 阶段前核对同一 Jira 已落地的版本 ID 和评论。
        self.assertEqual(task.cmd_advance(args), 3)
        from workflow import external_sync, repair_delivery
        jira_issue = {"key": "TAP-123", "fields": {"versions": [{"id": "91", "name": "fixture-version"}]}}
        current = task.load(self.base, "TAP-123")
        impact = repair_delivery.impact_receipt(current, {
            "issue": jira_issue, "source_ref": "fixture:jira/issue", "summary_ref": "fixture:jira/comment/91",
            "affected_version_ids": ["91"]})
        external_sync.save_receipt(self.base, current, "repair_impact", impact)
        self.assertEqual(task.cmd_advance(args), 0)
        self.task = task.load(self.base, "TAP-123")
        args.expected_stage = "pr_review"
        self.assertEqual(task.cmd_advance(args), 3)
        self.decide(evidence_id="run-2"); self.checkpoint("q4-acceptance")
        self.assertEqual(task.cmd_advance(args), 0)
        recovered = task.load(self.base, "TAP-123")
        self.assertEqual(recovered["stage"], "ci_validation")
        self.assertEqual(recovered["run_id"], args.expected_run_id)
        self.assertEqual(recovered["repositories"], self.task["repositories"])
        self.assertEqual([x["raw_result"] for x in self.view()["items"]["case-a"]["executions"]],
                         ["FAIL", "PASS"])
        self.task = recovered
        jira_input = self.base / "jira-tests.json"
        jira_input.write_text(json.dumps({"source_ref": "fixture:jira",
            "issue": {"key": "TAP-123", "fields": {"versions": jira_issue["fields"]["versions"], "issuelinks": [
                {"type": {"inward": "is tested by", "outward": "tests"}, "inwardIssue": {
                    "key": "TAP-T1", "fields": {"issuetype": {"name": "Test"}}}}]}},
            "linked_test_details": [{"key": "TAP-T1", "test_type": "Manual",
                                     "case_version": "test-v1", "source_ref": "fixture:jira/TAP-T1"}]}))
        self.assertFalse(pr_ready.check(self.base, "TAP-123", jira_input)["preflight_ready"])
        self.task["repositories"][0].update(pull_request="1", worktree={"final_revision": "a" * 40})
        self.save_task()
        checks = ci.load_state(self.base, "TAP-123", "1", "tapdata/tapdata")
        checks["history"].append({"head": "a" * 40, "verdict": "success"})
        ci.save_state(self.base, "TAP-123", "1", checks)
        self.assertFalse(pr_ready.check(self.base, "TAP-123", jira_input)["preflight_ready"])
        self.automatic_checkpoint()
        self.decide(evidence_id="run-2")
        self.checkpoint("q4-acceptance")
        blocked = pr_ready.check(self.base, "TAP-123", jira_input)
        self.assertFalse(blocked["preflight_ready"])
        self.assertIn("飞书客户版本清单", blocked["affected_versions_todo"]["problems"][0])
        current = task.load(self.base, "TAP-123")
        coverage = {
            "inventory_url": quality.config(self.base, current)["pr_ready"]["customer_version_inventory"],
            "inventory_revision": "159",
            "inventory_complete": False,
            "in_use_versions": ["fixture-version", "other-version"],
            "assessments": {"fixture-version": {"status": "affected", "source_ref": "fixture:reproduction",
                                                "jira_version_id": "91"}},
        }
        payload = {"issue": jira_issue, "source_ref": "fixture:jira/issue", "summary_ref": "fixture:jira/comment/91",
                   "affected_version_ids": ["91"], "customer_version_coverage": coverage}
        external_sync.save_receipt(self.base, current, "repair_impact", repair_delivery.impact_receipt(current, payload))
        blocked = pr_ready.check(self.base, "TAP-123", jira_input)
        self.assertFalse(blocked["preflight_ready"])
        self.assertIn("飞书客户版本清单覆盖待补齐", blocked["affected_versions_todo"]["problems"])
        self.assertIn("客户在用版本待核实：other-version", blocked["affected_versions_todo"]["problems"])
        coverage["assessments"]["other-version"] = {"status": "affected", "source_ref": "fixture:release",
                                                    "jira_version_id": "92"}
        with self.assertRaisesRegex(ValueError, "客户受影响版本未纳入 Jira"):
            repair_delivery.impact_receipt(current, payload)
        coverage["inventory_complete"] = True
        coverage["assessments"]["other-version"] = {"status": "unaffected", "source_ref": "fixture:release"}
        external_sync.save_receipt(self.base, current, "repair_impact", repair_delivery.impact_receipt(current, payload))
        ready = pr_ready.check(self.base, "TAP-123", jira_input)
        self.assertTrue(ready["preflight_ready"], ready)
        self.assertTrue(ready["jira_status_todos"])
        self.assertIsNone(ready["affected_versions_todo"])
        before = task_store.task_path(self.base, "TAP-123").read_bytes()

        # 续接时 Jira 字段可能已变化，即使本地回执仍有效也要提示补齐。
        snapshot = json.loads(jira_input.read_text())
        from projects.tapdata.scripts import affected_versions
        settings = SimpleNamespace(command="ready", inventory_input=None)
        observation = {"inventory_url": coverage["inventory_url"], "inventory_revision": "160",
                       "inventory_complete": True}
        with mock.patch.object(affected_versions, "read_inventory", return_value=observation):
            stale, _ = affected_versions.run(settings, self.base, current, coverage["inventory_url"], snapshot)
        self.assertFalse(stale["preflight_ready"])
        self.assertIn("飞书客户版本清单已变化或未完整读取，重新运行影响版本计划",
                      stale["affected_versions_todo"]["problems"])
        observation["inventory_revision"] = coverage["inventory_revision"]
        with mock.patch.object(affected_versions, "read_inventory", return_value=observation):
            fresh, _ = affected_versions.run(settings, self.base, current, coverage["inventory_url"], snapshot)
        self.assertTrue(fresh["preflight_ready"])

        changed = copy.deepcopy(snapshot)
        changed["issue"]["fields"]["versions"] = [{"id": "92", "name": "another-version"}]
        blocked = pr_ready.check_snapshot(self.base, "TAP-123", changed)
        self.assertFalse(blocked["preflight_ready"])
        self.assertEqual(blocked["affected_versions_todo"]["command"]["action"], "plan")
        self.assertIn("Jira versions 已变化，重新核对本轮影响版本",
                      blocked["checks"]["task_checks"]["problems"])

        outstanding = {"run_id": "run-previous", "operation_id": "impact-pending",
                       "source_ref": "fixture:jira/pending-version-write",
                       "fields": {"versions": [{"id": "91"}]}}
        with mock.patch.object(external_sync.jira_status, "pending_field_writes", return_value=[outstanding]):
            blocked = pr_ready.check_snapshot(self.base, "TAP-123", snapshot)
        self.assertFalse(blocked["preflight_ready"])
        recovery = blocked["affected_versions_todo"]
        self.assertEqual(recovery["next_action"], "maintenance_handoff")
        self.assertEqual(recovery["operations"], [{"run_id": "run-previous", "operation_id": "impact-pending"}])
        self.assertNotIn("command", recovery)

        self.assertTrue(pr_ready.check(self.base, "TAP-123", jira_input)["preflight_ready"])
        self.assertEqual(task_store.task_path(self.base, "TAP-123").read_bytes(), before)
        # 另一提交的绿色 CI 不能替代当前任务 Head 的验证。
        checks["history"].append({"head": "b" * 40, "verdict": "success"})
        ci.save_state(self.base, "TAP-123", "1", checks)
        self.assertFalse(pr_ready.check(self.base, "TAP-123", jira_input)["preflight_ready"])

    def test_proposed_test_key_does_not_invalidate_q2_selection(self):
        self.plan(case_status="proposed", checkpoint="q3-draft"); self.select()
        self.assertTrue(self.view()["items"]["case-a"]["selected"])
        plan = self.view()["items"]["case-a"]["plan"]
        before = authorization.plan_digest(self.task)
        selected = self.view()["items"]["case-a"]["plan_digest"]
        self.apply("item", {"plan": dict(plan, case_ref="TAP-456", case_version="jira-v2"),
                            "reason": "回读已计划创建的 Jira Test"})
        self.assertTrue(self.view()["items"]["case-a"]["selected"])
        self.assertEqual(selected, self.view()["items"]["case-a"]["plan_digest"])
        self.assertEqual(before, authorization.plan_digest(task_store.read_task(self.base)))

    def test_repository_result_rejects_url_without_writing_and_accepts_number(self):
        repo = self.task['repositories'][0]['repository']
        args = SimpleNamespace(dir=self.base, issue_key=self.task['issue_key'],
            expected_run_id=self.task['run_id'], repo=repo, pr='https://github.com/' + repo + '/pull/3615',
            ci=None, delivery_input=None, repair_delivery_digest=None, decision_ref=None)
        before = task_store.read_task(self.base)
        with self.assertRaisesRegex(ValueError, '正整数编号'):
            task.cmd_repository_record(args)
        self.assertEqual(before, task_store.read_task(self.base))
        args.pr = '3615'
        self.assertEqual(0, task.cmd_repository_record(args))
        self.assertEqual('3615', task_store.read_task(self.base)['repositories'][0]['pull_request'])

    def test_identical_ci_observations_keep_confirmation_digest(self):
        state = {'repository': 'tapdata/tapdata', 'pr': '1', 'run_id': 'run',
                 'history': [{'head': 'a' * 40, 'verdict': 'success', 'source': 'gh',
                              'checks': [{'name': 'unit', 'conclusion': 'SUCCESS'},
                                         {'name': 'it', 'conclusion': 'SUCCESS'}], 'at': 'first'}]}
        expected = quality.digest(ci.confirmation_state(state))
        observation = copy.deepcopy(state['history'][0])
        observation.update(at='later')
        observation['checks'].reverse()
        state['history'].append(observation)
        self.assertEqual(expected, quality.digest(ci.confirmation_state(state)))
        observation['checks'][0]['conclusion'] = 'FAILURE'
        self.assertNotEqual(expected, quality.digest(ci.confirmation_state(state)))

    def select(self, key="case-a"):
        return self.apply("select", {"item_id": key, "digest": self.view()["items"][key]["plan_digest"], "proof": proof()})

    def execute(self, key="case-a", result="PASS", execution_id="run-1", origin="local_maven", kind="none", **changes):
        plan = self.view()["items"][key]["plan"]
        execution = {k: plan[k] for k in ("case_ref", "case_version", "method", "repository", "target_revision")}
        execution.update(id=execution_id, origin=origin, source_ref="fixture:report/" + execution_id,
                         environment="local-fixture", observed_at=proof()["at"], raw_result=result,
                         failure_kind=kind, observation="观察目标断言与报告")
        if result == "NOT_RUN":
            execution["nonexecution_reason"] = "夹具环境未就绪"
        execution.update(changes)
        return self.apply("execute", {"item_id": key, "execution": execution})

    def decide(self, key="case-a", outcome="accept", evidence_id="run-1", **fields):
        decision = {"outcome": outcome, "reason": "测试用户检查证据后决断", "proof": proof()}
        if evidence_id and self.view()["items"][key]["executions"]:
            decision["evidence_id"] = evidence_id
        decision.update(fields)
        return self.apply("decide", {"item_id": key, "digest": self.view()["items"][key]["digest"], "decision": decision})

    def checkpoint(self, cp, outcome="accept", **fields):
        return self.apply("checkpoint", {"checkpoint": cp, "digest": self.view()["checkpoints"][cp]["digest"],
                           "decision": dict(outcome=outcome, reason="检查点已完整核对", proof=proof(), **fields)})

    def automatic_checkpoint(self, cp="q3-draft"):
        return self.apply("auto_checkpoint", {"checkpoint": cp,
                           "digest": self.view()["checkpoints"][cp]["automatic_digest"],
                           "reason": "已确认方案的全部首轮执行证据均符合预期"})

    def test_multiple_items_single_method_and_phase(self):
        self.plan(); self.plan("case-b", "manual")
        self.select(); self.select("case-b")
        view = self.checkpoint("q2-plan")
        self.assertEqual(view["checkpoints"]["q2-plan"]["not_due"], ["case-a", "case-b"])
        self.assertTrue(view["checkpoints"]["q2-plan"]["reviewed"])
        invalid = dict(view["items"]["case-a"]["plan"], method=["integration", "manual"])
        with self.assertRaises(ValueError):
            self.apply("item", {"plan": invalid, "reason": "多方式不合法"})
        with self.assertRaises(ValueError):
            self.checkpoint("q4-acceptance")

    def test_q1_requires_identity_but_writes_only_to_station(self):
        local = self.product / ".local"
        config = local / "product.json"
        before = config.read_bytes()
        config.unlink()
        local.rmdir()
        with self.assertRaisesRegex(ValueError, "产品身份"):
            self.checkpoint("q1-intake", outcome="not_applicable")
        self.assertFalse(local.exists())
        self.assertFalse(quality.state_path(self.base, self.task).exists())
        source_product(self.product)
        self.checkpoint("q1-intake", outcome="not_applicable")
        self.assertTrue(quality.state_path(self.base, self.task).is_file())
        self.assertEqual([config], list(local.iterdir()))
        self.assertEqual(before, config.read_bytes())

    def test_before_fix_reproduction_preserves_fail(self):
        self.plan(before=True); self.select()
        self.execute(result="FAIL", kind="environment")
        with self.assertRaisesRegex(ValueError, "环境失败"):
            self.decide()
        self.execute(result="FAIL", kind="assertion", execution_id="run-2")
        view = self.decide(evidence_id="run-2")
        self.assertTrue(view["items"]["case-a"]["decision_valid"])
        self.assertEqual(view["items"]["case-a"]["executions"][-1]["raw_result"], "FAIL")
        self.checkpoint("q2-plan")

    def test_unavailable_and_risk_are_not_pass(self):
        self.plan(before=True); self.select(); self.execute(result="NOT_RUN")
        with self.assertRaises(ValueError):
            self.decide(outcome="accept_risk")
        self.decide(outcome="accept_risk", owner="测试责任人", follow_up="修复后回归")
        view = self.checkpoint("q2-plan")
        self.assertTrue(view["checkpoints"]["q2-plan"]["reviewed"])
        self.assertEqual(view["items"]["case-a"]["executions"][0]["raw_result"], "NOT_RUN")

    def test_defer_requires_owner_and_deadline_and_rework_holds(self):
        self.plan(); self.select()
        with self.assertRaisesRegex(ValueError, "deadline"):
            self.decide(outcome="defer", owner="tester", follow_up="补测")
        with self.assertRaisesRegex(ValueError, "deadline"):
            self.decide(outcome="accept_risk", owner="tester", follow_up="补测", deadline="明天")
        self.decide(outcome="defer", owner="tester", follow_up="补测",
                    deadline=(datetime.now(timezone.utc) + timedelta(days=2)).isoformat())
        self.checkpoint("q4-acceptance")
        self.decide(outcome="rework", owner="dev", follow_up="修改再测")
        with self.assertRaisesRegex(ValueError, "返工"):
            self.checkpoint("q4-acceptance")

    def test_raw_results_and_latest_applicable_execution(self):
        self.plan(); self.select(); self.execute(); self.decide()
        for index, result in enumerate(("FAIL", "SKIPPED", "NOT_RUN", "UNKNOWN")):
            self.execute(result=result, kind="assertion" if result == "FAIL" else "none", execution_id="retry-%s" % index)
            self.assertFalse(self.view()["items"]["case-a"]["decision_valid"])
            with self.assertRaises(ValueError):
                self.decide(evidence_id="run-1")
            with self.assertRaises(ValueError):
                self.decide(evidence_id="retry-%s" % index)
        self.execute(execution_id="ci-run-2", origin="ci")
        self.decide(evidence_id="ci-run-2")
        with self.assertRaisesRegex(ValueError, "执行编号"):
            self.execute(execution_id="ci-run-2", origin="ci")

    def test_changed_item_invalidates_only_affected_confirmation(self):
        plan = self.plan(); self.plan("case-b", "manual")
        self.select(); self.select("case-b")
        self.execute(); self.decide()
        self.execute("case-b", origin="manual"); self.decide("case-b")
        self.apply("item", {"plan": dict(plan, criterion="新预期"), "reason": "范围调整"})
        self.assertFalse(self.view()["items"]["case-a"]["selected"])
        self.assertTrue(self.view()["items"]["case-b"]["decision_valid"])
        with self.assertRaises(ValueError):
            self.decide()
        self.apply("item", {"plan": plan, "reason": "恢复旧计划也须再次确认"})
        self.assertFalse(self.view()["items"]["case-a"]["selected"])

    def test_stale_target_and_method_evidence_rejected(self):
        self.plan(); self.select()
        for key, value in (("target_revision", "b" * 40), ("case_version", "old-test"), ("case_ref", "another-case"), ("repository", "tapdata/tapdata-manager")):
            self.execute(execution_id="wrong-" + key.replace("_", "-"), **{key: value})
            with self.assertRaises(ValueError):
                self.decide(evidence_id="wrong-" + key.replace("_", "-"))

    def test_proof_digest_unknown_version_corruption(self):
        self.plan()
        for payload in ({"item_id": "case-a", "digest": "stale", "proof": proof()},
                        {"item_id": "case-a", "digest": self.view()["items"]["case-a"]["plan_digest"], "proof": {"confirmed": True}}):
            with self.assertRaises(ValueError):
                self.apply("select", payload)
        path = quality.state_path(self.base, self.task)
        for bad in ('{"schema_version":99}', '{broken'):
            path.write_text(bad)
            with self.assertRaises(ValueError):
                quality.load(self.base, self.task)
            self.assertEqual(path.read_text(), bad)

    def test_cas_process_concurrency_and_crash_before_replace(self):
        command = {"action": "draft", "payload": {"id": "summary", "body": "测试草稿"}}
        ctx = multiprocessing.get_context("fork")
        queue = ctx.Queue()
        processes = [ctx.Process(target=concurrent_apply, args=(self.base, self.task["run_id"], 0, command, queue)) for _ in range(2)]
        for process in processes: process.start()
        for process in processes: process.join(15); self.assertEqual(process.exitcode, 0)
        self.assertCountEqual([queue.get(timeout=1), queue.get(timeout=1)], ["saved", "stale"])
        prior = quality.state_path(self.base, self.task).read_bytes()
        with mock.patch.object(quality.os, "replace", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.apply("draft", {"id": "summary", "body": "修改正文"})
        self.assertEqual(quality.state_path(self.base, self.task).read_bytes(), prior)

    def publication(self):
        self.apply("draft", {"id": "summary", "body": "测试报告：尚未验证"})
        d = self.view()["publications"]["summary"]["digest"]
        self.apply("confirm", {"id": "summary", "digest": d, "proof": proof()})
        return self.apply("prepare_write", {"id": "summary", "digest": d})["publications"]["summary"]

    def publish_checkpoint(self, cp):
        self.apply("draft", {"id": cp, "checkpoint": cp, "body": self.view()["checkpoints"][cp]["publication_body"]})
        record = self.view()["publications"][cp]
        self.apply("confirm", {"id": cp, "digest": record["digest"], "proof": proof()})
        record = self.apply("prepare_write", {"id": cp, "digest": record["digest"]})["publications"][cp]
        self.apply("receipt", {"id": cp, "operation_id": record["operation_id"], "result": "created", "comment_id": cp})
        return self.apply("readback", {"id": cp, "operation_id": record["operation_id"], "site": record["site"],
                         "issue_key": "TAP-123", "comment_id": cp, "body": record["body"], "source_ref": "fixture:jira/" + cp})

    def test_plan_confirmation_survives_code_and_execution_but_not_plan_change(self):
        self.checkpoint("q1-intake", outcome="not_applicable")
        plan = self.plan()
        plan["target_revision"] = "pending"
        self.apply("item", {"plan": plan, "reason": "尚未编码"})
        self.select(); self.checkpoint("q2-plan")
        self.publish_checkpoint("q2-plan")
        before = self.view()["checkpoints"]["q2-plan"]["digest"]
        plan["target_revision"] = "a" * 40
        self.apply("item", {"plan": plan, "reason": "绑定实际提交"})
        self.assertTrue(self.view()["items"]["case-a"]["selected"])
        self.execute(); self.decide(); self.checkpoint("q4-acceptance")
        self.task["facts"]["verification"] = "完成首轮测试"; self.save_task()
        ci_state = ci.load_state(self.base, "TAP-123", "1", "tapdata/tapdata")
        ci_state["history"].append({"head": "a" * 40, "verdict": "success"})
        ci.save_state(self.base, "TAP-123", "1", ci_state)
        view = self.view()
        self.assertTrue(view["checkpoints"]["q1-intake"]["reviewed"])
        self.assertTrue(view["checkpoints"]["q2-plan"]["published"])
        self.assertEqual(view["checkpoints"]["q2-plan"]["digest"], before)
        self.assertFalse(view["checkpoints"]["q4-acceptance"]["reviewed"])
        self.apply("item", {"plan": dict(plan, steps="改变验证步骤"), "reason": "调整方案"})
        self.assertFalse(self.view()["checkpoints"]["q2-plan"]["reviewed"])
        self.assertFalse(self.view()["checkpoints"]["q2-plan"]["published"])

    def test_precise_manual_evidence_and_actionable_handoff(self):
        plan = self.plan(method="manual"); self.select()
        for revision in ("develop", "fix/TAP-123", "a3561f47", "pending", "a" * 40 + ":worktree:" + "b" * 64):
            with self.assertRaisesRegex(ValueError, "完整提交 SHA"):
                self.execute(origin="manual", target_revision=revision)
        self.assertEqual(self.view()["items"]["case-a"]["executions"], [])
        handoff = self.view()["checkpoints"]["q4-acceptance"]["handoff"]
        self.assertEqual(handoff["verify"][0]["steps"], plan["steps"])
        self.assertEqual(handoff["verify"][0]["target_revision"], "a" * 40)
        self.assertIn("精确提交 SHA", handoff["return"])
        self.execute(origin="manual"); self.decide()
        self.apply("item", {"plan": dict(plan, target_revision="b" * 40), "reason": "新提交"})
        self.assertTrue(self.view()["items"]["case-a"]["selected"])
        self.assertFalse(self.view()["items"]["case-a"]["decision_valid"])

    def test_worktree_evidence_allowed_before_final_acceptance(self):
        plan = self.plan()
        plan.update(checkpoint="q3-draft", target_revision="a" * 40 + ":worktree:" + "b" * 64)
        self.apply("item", {"plan": plan, "reason": "首轮工作区验证"})
        self.select(); self.execute(); self.decide()
        plan["checkpoint"] = "q4-acceptance"
        self.apply("item", {"plan": plan, "reason": "改为最终验收"})
        self.select()
        with self.assertRaisesRegex(ValueError, "完整提交 SHA"):
            self.decide()

    def test_tapdata_node_unit_evidence_passes_q3_and_q4_at_exact_commit(self):
        self.plan(method="unit")
        self.select()
        self.checkpoint("q2-plan")
        with self.assertRaisesRegex(ValueError, "完整提交 SHA"):
            self.execute(origin="local_node", target_revision="a" * 40 + ":worktree:" + "b" * 64)

        self.execute(origin="local_node", environment="Node v20; node --test unit.test.mjs")
        self.automatic_checkpoint()
        self.decide()
        self.checkpoint("q4-acceptance")

        view = self.view()
        evidence = view["items"]["case-a"]["executions"][0]
        self.assertEqual("local_node", evidence["origin"])
        self.assertEqual(view["items"]["case-a"]["plan"]["case_version"], evidence["case_version"])
        self.assertTrue(view["checkpoints"]["q3-draft"]["reviewed"])
        self.assertTrue(view["checkpoints"]["q4-acceptance"]["reviewed"])

    def test_project_can_select_non_maven_worktree_evidence(self):
        path = self.product / "projects/tapdata/quality.json"
        rules = json.loads(path.read_text())
        rules["methods"]["unit"].update(origins=["local_python", "ci"], worktree_origins=["local_python"])
        path.write_text(json.dumps(rules))
        plan = self.plan(method="unit")
        plan.update(checkpoint="q3-draft", target_revision="a" * 40 + ":worktree:" + "b" * 64)
        self.apply("item", {"plan": plan, "reason": "项目本地 Python 验证"})
        self.select()
        with self.assertRaisesRegex(ValueError, "完整提交 SHA"):
            self.execute(origin="ci")
        self.execute(origin="local_python")
        self.decide()
        self.assertTrue(self.view()["items"]["case-a"]["decision_valid"])
        plan["checkpoint"] = "q4-acceptance"
        self.apply("item", {"plan": plan, "reason": "最终验收仍需提交"})
        self.select()
        with self.assertRaisesRegex(ValueError, "完整提交 SHA"):
            self.decide()

    def test_explicit_empty_worktree_origins_disables_legacy_permission(self):
        path = self.product / "projects/tapdata/quality.json"
        rules = json.loads(path.read_text())
        rules["methods"]["unit"]["worktree_origins"] = []
        path.write_text(json.dumps(rules))
        self.plan(method="unit")
        with self.assertRaisesRegex(ValueError, "完整提交 SHA"):
            self.execute(target_revision="a" * 40 + ":worktree:" + "b" * 64)
        self.assertEqual(self.view()["items"]["case-a"]["executions"], [])
        self.execute()

    def test_invalid_worktree_origin_configuration_fails_closed(self):
        path = self.product / "projects/tapdata/quality.json"
        rules = json.loads(path.read_text())
        for value in ("local_maven", None, ["unknown"], ["local_maven", "local_maven"], [""], [{}]):
            with self.subTest(value=value):
                rules["methods"]["unit"]["worktree_origins"] = value
                path.write_text(json.dumps(rules))
                with self.assertRaisesRegex(ValueError, "worktree_origins"):
                    quality.config(self.base)

    def test_legacy_worktree_event_rules_remain_replayable(self):
        self.plan(method="unit")
        revision = "a" * 40 + ":worktree:" + "b" * 64
        self.execute(target_revision=revision)
        state = quality.load(self.base, self.task)
        for event in state["events"]:
            for method in event["rules"]["methods"].values():
                method.pop("worktree_origins", None)
        model = quality.replay(state)
        self.assertEqual(model["items"]["case-a"]["executions"][0]["target_revision"], revision)

    def test_worktree_fingerprint_ignores_textconv_and_invalidates_evidence(self):
        self.task["repositories"] = self.task["repositories"][:1]
        repo = self.base / "source/tapdata/tapdata"
        repo.mkdir(parents=True)
        def git(*args):
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout.decode().strip()
        git("init", "-q")
        (repo / ".gitattributes").write_text("*.txt diff=fixture\n")
        file = repo / "tracked.txt"
        file.write_text("before")
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "fixture")
        head = git("rev-parse", "HEAD")
        marker = repo / ".git/converter-called"
        converter = repo / ".git/converter.py"
        converter.write_text("from pathlib import Path\nPath(%r).write_text('called')\nprint('constant')\n" % str(marker))
        git("config", "diff.fixture.textconv", shlex.quote(sys.executable) + " " + shlex.quote(str(converter)))
        self.assertEqual(head, quality.git_revision(repo))
        self.task["repositories"][0]["worktree"] = {"status": "prepared", "path": str(repo)}
        self.save_task()
        plan = self.plan()
        self.apply("item", {"plan": dict(plan, target_revision=head), "reason": "绑定真实源码"})
        self.select(); self.execute(); self.decide()
        self.assertTrue(self.view()["items"]["case-a"]["decision_valid"])
        file.write_text("after")
        changed = quality.git_revision(repo)
        self.assertNotEqual(head, changed)
        self.assertTrue(quality.exact_worktree(changed))
        self.assertFalse(self.view()["items"]["case-a"]["decision_valid"])
        file.write_text("another change")
        self.assertNotEqual(changed, quality.git_revision(repo))
        self.assertFalse(marker.exists(), "源码指纹不得运行 textconv 转换器")
        file.write_text("before")
        self.assertEqual(head, quality.git_revision(repo))

    def test_worktree_fingerprint_frames_untracked_names_content_and_type(self):
        repo = self.base / "fingerprint-repo"
        repo.mkdir()
        def git(*args):
            return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout.decode().strip()
        git("init", "-q")
        git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "fixture", "--allow-empty")
        head = git("rev-parse", "HEAD")
        self.assertEqual(head, quality.git_revision(repo))
        first = repo / "a"
        first.write_bytes(b"bc")
        first.chmod(0o644)
        original = quality.git_revision(repo)
        self.assertEqual(original, quality.git_revision(repo))
        first.unlink()
        second = repo / "ab"
        second.write_bytes(b"c")
        second.chmod(0o644)
        self.assertNotEqual(original, quality.git_revision(repo))
        second.unlink()
        first.write_bytes(b"bc")
        first.chmod(0o644)
        self.assertEqual(original, quality.git_revision(repo))
        first.chmod(0o755)
        self.assertNotEqual(original, quality.git_revision(repo))
        first.unlink()
        first.symlink_to("bc")
        self.assertNotEqual(original, quality.git_revision(repo))
        first.unlink()
        os.symlink(b"target-\xff", os.fsencode(first))
        self.assertTrue(quality.exact_worktree(quality.git_revision(repo)))
        first.unlink()
        self.assertEqual(head, quality.git_revision(repo))
        first.write_bytes(b"tracked")
        git("add", "a")
        git("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "tracked")
        clean = quality.git_revision(repo)
        first.write_bytes(b"changed")
        self.assertNotEqual(clean, quality.git_revision(repo))

    def test_renamed_untracked_content_invalidates_quality_decision(self):
        self.task["repositories"] = self.task["repositories"][:1]
        repo = self.base / "source/tapdata/tapdata"
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.test",
                        "commit", "-qm", "fixture", "--allow-empty"], check=True)
        (repo / "a").write_bytes(b"bc")
        revision = quality.git_revision(repo)
        self.task["repositories"][0]["worktree"] = {"status": "prepared", "path": str(repo)}
        self.save_task()
        plan = self.plan(method="unit", checkpoint="q3-draft")
        self.apply("item", {"plan": dict(plan, target_revision=revision), "reason": "绑定未提交代码"})
        self.select(); self.execute(); self.decide()
        self.assertTrue(self.view()["items"]["case-a"]["decision_valid"])
        (repo / "a").unlink()
        (repo / "ab").write_bytes(b"c")
        self.assertFalse(self.view()["items"]["case-a"]["decision_valid"])

    def test_verified_clean_commit_survives_neutral_checkout(self):
        self.task["repositories"] = self.task["repositories"][:1]
        repo = self.base / "source/tapdata/tapdata"; repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.test",
                        "commit", "-qm", "fixture", "--allow-empty"], check=True)
        sha = quality.git_revision(repo)
        self.task["repositories"][0]["worktree"] = {"status": "prepared", "path": str(repo)}; self.save_task()
        plan = self.plan()
        self.apply("item", {"plan": dict(plan, target_revision=sha), "reason": "核验目标提交"})
        self.select(); self.execute(); self.decide(); self.checkpoint("q4-acceptance")
        self.publish_checkpoint("q4-acceptance")
        subprocess.run(["git", "-C", str(repo), "checkout", "--detach", sha], check=True, capture_output=True)
        view = self.view()
        self.assertTrue(view["checkpoints"]["q4-acceptance"]["reviewed"])
        self.assertTrue(view["checkpoints"]["q4-acceptance"]["published"])
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.test",
                        "commit", "-qm", "new candidate", "--allow-empty"], check=True)
        self.assertFalse(self.view()["checkpoints"]["q4-acceptance"]["reviewed"])

    def test_checkpoint_publication_warns_without_blocking_and_preserves_binding(self):
        self.plan(); self.select(); self.execute(); self.automatic_checkpoint()
        self.assertEqual(quality.advance_problems(self.base, self.task, "pr_review"), [])
        from workflow import external_sync
        self.assertTrue(any(w["kind"] == "checkpoint:q3-draft" for w in external_sync.warnings(self.base, self.task)))
        self.publication()
        self.assertFalse(self.view()["checkpoints"]["q3-draft"]["published"])
        with self.assertRaisesRegex(ValueError, "完整 publication_body"):
            self.apply("draft", {"id": "wrong", "checkpoint": "q3-draft", "body": "略"})
        record = self.view()["publications"]["summary"]
        self.apply("readback", {"id": "summary", "operation_id": record["operation_id"], "site": record["site"],
                   "issue_key": "TAP-123", "comment_id": "1", "body": record["body"], "source_ref": "fixture:jira/1"})
        self.publish_checkpoint("q3-draft")
        self.assertEqual(quality.advance_problems(self.base, self.task, "pr_review"), [])

    def test_old_event_rules_preserve_replay_without_reinterpreting_evidence(self):
        rules = quality.config(self.base)
        for key in ("contract_revision", "commit_evidence_checkpoint", "require_checkpoint_publication"):
            rules.pop(key, None)
        plan = self.plan()
        plan["target_revision"] = "develop"
        state = {"events": [{"command": {"action": "item", "payload": {"plan": plan, "reason": "旧记录"}},
                              "rules": rules, "context": quality.context(self.base, self.task)}]}
        self.assertEqual(quality.replay(state)["items"]["case-a"]["plan"]["target_revision"], "develop")

    def test_write_confirmation_unknown_receipt_and_readback(self):
        self.apply("draft", {"id": "summary", "body": "草稿"})
        d = self.view()["publications"]["summary"]["digest"]
        with self.assertRaises(ValueError): self.apply("prepare_write", {"id": "summary", "digest": d})
        record = self.publication()
        op = record["operation_id"]
        self.apply("receipt", {"id": "summary", "operation_id": op, "result": "unknown"})
        with self.assertRaises(ValueError): self.apply("prepare_write", {"id": "summary", "digest": record["digest"]})
        readback = {"id": "summary", "operation_id": op, "site": record["site"], "issue_key": "TAP-123", "comment_id": "100", "body": "different", "source_ref": "fixture:jira/100"}
        with self.assertRaises(ValueError): self.apply("readback", readback)
        self.assertEqual(self.view()["publications"]["summary"]["status"], "unknown")
        view = self.apply("readback", dict(readback, body=record["body"]))
        self.assertEqual(view["publications"]["summary"]["status"], "verified")

    def test_unknown_comment_allows_different_publication_and_survives_summary(self):
        original = self.publication()
        self.apply("receipt", {"id": "summary", "operation_id": original["operation_id"], "result": "unknown"})
        self.apply("draft", {"id": "next-stage", "body": "下一阶段的独立评论"})
        record = self.view()["publications"]["next-stage"]
        self.apply("confirm", {"id": "next-stage", "digest": record["digest"], "proof": proof()})
        next_record = self.apply("prepare_write", {"id": "next-stage", "digest": record["digest"]})["publications"]["next-stage"]
        self.apply("receipt", {"id": "next-stage", "operation_id": next_record["operation_id"], "result": "deferred", "reason": "服务明确拒绝，未写入"})
        from workflow import external_sync
        warnings = external_sync.warnings(self.base, self.task)
        self.assertTrue(any(w["kind"] == "comment:summary" and w["status"] == "unknown" for w in warnings))
        self.assertTrue(any(w["kind"] == "comment:next-stage" and w["status"] == "deferred" for w in warnings))
        text = evidence.build_summary(self.task, None, [], [], task.admission(self.base), sync_warnings=warnings)
        self.assertIn("执行过程被跳过的处理与警告", text)
        self.assertIn("服务明确拒绝", text)
        with self.assertRaises(ValueError):
            self.apply("receipt", {"id": "summary", "operation_id": original["operation_id"], "result": "deferred", "reason": "猜测失败"})

    def test_checkpoint_comment_uses_applicable_execution(self):
        from workflow import station_replan

        self.assertIsNone(station_replan.rollback_problem(self.base, self.product))
        self.plan(); self.select()
        self.execute(execution_id="current-pass")
        self.execute(execution_id="historical-fail", result="FAIL", kind="assertion", target_revision="b" * 40)
        self.decide(evidence_id="current-pass")
        self.checkpoint("q4-acceptance")
        self.automatic_checkpoint()
        for checkpoint in ("q3-draft", "q4-acceptance"):
            body = self.view()["checkpoints"][checkpoint]["publication_body"]
            self.assertIn("：PASS；依据：", body)
            self.assertIn("fixture:report/current-pass", body)
            self.assertNotIn("historical-fail", body)
            self.assertNotIn("结果：FAIL", body)
        self.checkpoint("q2-plan")
        self.assertNotIn("结果：", self.view()["checkpoints"]["q2-plan"]["publication_body"])
        checkpoint = "q4-acceptance"
        self.apply("draft", {"id": "current-acceptance", "checkpoint": checkpoint,
                             "body": self.view()["checkpoints"][checkpoint]["publication_body"]})
        self.assertIn("新版质量证据", station_replan.rollback_problem(self.base, self.product))

    def test_rollback_rejects_new_checkpoint_without_withdrawal_or_draft(self):
        from workflow import station_replan

        self.assertIsNone(station_replan.rollback_problem(self.base, self.product))
        self.checkpoint("q1-intake")
        self.assertIn("新版质量证据", station_replan.rollback_problem(self.base, self.product) or "")

    def test_rollback_rejects_new_execution_time_without_withdrawal(self):
        from workflow import station_replan

        self.plan()
        self.execute()
        self.assertIsNone(station_replan.rollback_problem(self.base, self.product))
        self.execute(execution_id="with-time", executed_at=proof()["at"])
        self.assertIn("实际执行时间", station_replan.rollback_problem(self.base, self.product) or "")

    def test_rollback_rejects_new_unscoped_comment_draft(self):
        from workflow import station_replan

        self.assertIsNone(station_replan.rollback_problem(self.base, self.product))
        self.apply("draft", {"id": "summary", "body": "精确的 Jira 总结草稿"})
        self.assertIn("draft 记录使用了新版质量证据", station_replan.rollback_problem(self.base, self.product) or "")

    def test_checkpoint_comment_preserves_checkpoint_handoff(self):
        deadline = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        self.checkpoint("q1-intake", outcome="defer", owner="接力负责人", follow_up="补齐任务事实", deadline=deadline)
        body = self.view()["checkpoints"]["q1-intake"]["publication_body"]
        for value in ("接力负责人", "补齐任务事实", deadline):
            self.assertIn(value, body)

    def test_old_run_warnings_only_keep_unresolved_writes(self):
        from workflow import external_sync
        statuses = ("draft", "confirmed", "deferred", "intent", "unknown", "created")
        for status in statuses:
            self.apply("draft", {"id": status, "body": "状态夹具：" + status})
            record = self.view()["publications"][status]
            if status == "draft":
                continue
            self.apply("confirm", {"id": status, "digest": record["digest"], "proof": proof()})
            if status == "confirmed":
                continue
            record = self.apply("prepare_write", {"id": status, "digest": record["digest"]})["publications"][status]
            if status != "intent":
                payload = {"id": status, "operation_id": record["operation_id"], "result": status}
                if status == "created":
                    payload["comment_id"] = "fixture-comment"
                if status == "deferred":
                    payload["reason"] = "明确未写入"
                self.apply("receipt", payload)
        current = [w for w in external_sync.warnings(self.base, self.task) if w["kind"].startswith("comment:")]
        self.assertEqual({w["kind"] for w in current}, {"comment:" + s for s in statuses})
        path = quality.state_path(self.base, self.task)
        original = path.read_bytes()
        old_run = self.task["run_id"]
        self.task["run_id"] = "run-abcdef012345"
        self.save_task()
        self.apply("draft", {"id": "current", "body": "当前 run 草稿"})
        warnings = [w for w in external_sync.warnings(self.base, self.task) if w["kind"].startswith("comment:")]
        self.assertEqual({w["kind"] for w in warnings}, {"comment:current", "comment:intent", "comment:unknown", "comment:created"})
        for warning in warnings:
            if warning["run_id"] == old_run:
                self.assertEqual(warning["status"], "unknown")
                self.assertIn("禁止盲目重发", warning["recovery"])
        self.assertEqual(path.read_bytes(), original)

    def test_checkpoint_comment_is_human_text_and_normalized_readback_checks_body(self):
        self.plan(); self.select(); self.execute(); self.automatic_checkpoint()
        body = self.view()["checkpoints"]["q3-draft"]["publication_body"]
        self.assertNotIn("记录：AO-", body)
        self.assertIn("目标故障路径：PASS", body)
        self.assertNotIn('"executions":', body)
        self.apply("draft", {"id": "human", "checkpoint": "q3-draft", "body": body})
        record = self.view()["publications"]["human"]
        self.apply("confirm", {"id": "human", "digest": record["digest"], "proof": proof()})
        record = self.apply("prepare_write", {"id": "human", "digest": record["digest"]})["publications"]["human"]
        payload = {"id": "human", "operation_id": record["operation_id"], "site": record["site"],
                   "issue_key": "TAP-123", "comment_id": "10", "source_ref": "fixture:comment/10", "body": body + "错误内容"}
        with self.assertRaises(ValueError):
            self.apply("readback", payload)
        payload["body"] = body.replace("\n", "\r\n")
        self.assertEqual(self.apply("readback", payload)["publications"]["human"]["status"], "verified")

    def test_prepare_write_ignores_quality_action_input_files(self):
        self.apply("draft", {"id": "q1-intake-jira", "body": "检查点评论"})
        record = self.view()["publications"]["q1-intake-jira"]
        self.apply("confirm", {"id": "q1-intake-jira", "digest": record["digest"], "proof": proof()})
        command = {"action": "prepare_write", "payload": {"id": "q1-intake-jira", "digest": record["digest"]}}
        (task_store.task_directory(self.base, "TAP-123") / "quality-prepare-q1.json").write_text(
            json.dumps(command), encoding="utf-8")
        view = self.apply("prepare_write", command["payload"])
        self.assertEqual(view["publications"]["q1-intake-jira"]["status"], "intent")

    def test_changed_draft_and_facts_require_new_confirmation(self):
        self.apply("draft", {"id": "summary", "body": "正文一"})
        d = self.view()["publications"]["summary"]["digest"]
        self.apply("confirm", {"id": "summary", "digest": d, "proof": proof()})
        self.apply("draft", {"id": "summary", "body": "正文二"})
        with self.assertRaises(ValueError): self.apply("prepare_write", {"id": "summary", "digest": d})
        d = self.view()["publications"]["summary"]["digest"]
        self.apply("confirm", {"id": "summary", "digest": d, "proof": proof()})
        self.task["facts"]["problem_version"] = "new-version"; self.save_task()
        with self.assertRaises(ValueError): self.apply("prepare_write", {"id": "summary", "digest": d})

    def test_old_run_isolation_rejects_late_receipt(self):
        record = self.publication(); old_run = self.task["run_id"]
        old_revision = self.view()["revision"]
        self.task["run_id"] = "run-fedcba987654"; self.save_task()
        self.assertEqual(self.view()["revision"], 0)
        with self.assertRaisesRegex(ValueError, "run 已变化"):
            quality.apply(self.base, "TAP-123", old_run, old_revision, {"action": "draft", "payload": {"id": "summary", "body": "x"}})
        with self.assertRaisesRegex(ValueError, "旧 run"):
            self.publication()
        before = quality.state_path(self.base, dict(self.task, run_id=old_run)).read_bytes()
        with self.assertRaisesRegex(ValueError, "run 已变化"):
            quality.apply(self.base, "TAP-123", old_run, old_revision, {"action": "readback", "payload": {
                "id": "summary", "operation_id": record["operation_id"], "site": record["site"],
                "issue_key": "TAP-123", "comment_id": "100", "body": record["body"], "source_ref": "fixture:jira/100"}})
        self.assertEqual(quality.state_path(self.base, dict(self.task, run_id=old_run)).read_bytes(), before)

    def test_archive_freezes_quality_ci_authorization_and_jira_writes(self):
        from workflow import jira_status, jira_watermark
        checks = ci.load_state(self.base, "TAP-123", "1", "tapdata/tapdata")
        self.task["archive_ref"] = {"scope": "product", "run_id": self.task["run_id"], "digest": "a" * 64}
        self.save_task()
        with task_store.task_state_lock(self.base, ownership=False):
            pass
        before = {p: p.read_bytes() for p in (self.base / ".agenticops").rglob("*") if p.is_file()}
        actions = [
            lambda: self.apply("draft", {"id": "late", "body": "归档后草稿"}),
            lambda: ci.save_state(self.base, "TAP-123", "1", checks),
            lambda: authorization.cmd_grant(SimpleNamespace(dir=self.base, issue_key="TAP-123", expected_run_id=self.task["run_id"])),
            lambda: jira_status.save_state(self.base, self.task, jira_status.load_state(self.base, self.task)),
            lambda: jira_watermark.save_state(self.base, self.task, jira_watermark.load_state(self.base, self.task)),
        ]
        for action in actions:
            with self.assertRaisesRegex(ValueError, "归档"):
                action()
        for script in ("jira_status.py", "jira_watermark.py"):
            result = subprocess.run([sys.executable, str(product_cli(self.base, "workflow/" + script)), "status",
                "--dir", str(self.base), "--issue-key", "TAP-123"], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, {p: p.read_bytes() for p in (self.base / ".agenticops").rglob("*") if p.is_file()})

    def test_ci_unknown_skipped_repo_run_isolation_and_cas(self):
        for checks, expected in (([{"status": "COMPLETED"}], "unknown"), ([{"conclusion": "SKIPPED"}], "skipped"),
                                 ([{"state": "alien"}], "unknown"), ([{"state": "SUCCESS"}], "success")):
            self.assertEqual(ci.classify(checks)[0], expected)
        a = ci.load_state(self.base, "TAP-123", "1", "tapdata/tapdata")
        b = copy.deepcopy(a)
        a["history"].append({"verdict": "failure"}); ci.save_state(self.base, "TAP-123", "1", a)
        self.assertEqual(ci.load_state(self.base, "TAP-123", "1", "tapdata/tapdata-manager")["history"], [])
        with self.assertRaises(ValueError): ci.save_state(self.base, "TAP-123", "1", b)
        self.task["run_id"] = "run-fedcba987654"; self.save_task()
        self.assertEqual(ci.current_states(self.base, self.task), [])
        with self.assertRaises(ValueError): ci.save_state(self.base, "TAP-123", "1", a)

    def test_ci_state_readers_reject_corruption_and_preserve_valid_state(self):
        valid = ci.load_state(self.base, "TAP-123", "1", "tapdata/tapdata")
        path = ci.state_path(self.base, "TAP-123", "1", "tapdata/tapdata")
        invalid = [None, [], True, 1, "private-fixture-state"]
        invalid += [dict(valid, revision=value) for value in (-1, True, "1", None)]
        invalid += [dict(valid, history=value) for value in (None, {}, [None], [1], [[]])]
        invalid.append(dict(valid, schema_version=2))
        for raw in [json.dumps(value).encode() for value in invalid] + [b'{bad', b'\xff']:
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                for read in (lambda: ci.load_state(self.base, "TAP-123", "1", "tapdata/tapdata"),
                             lambda: ci.current_states(self.base, self.task)):
                    with self.assertRaisesRegex(ValueError, "CI 状态"):
                        read()
                self.assertEqual(raw, path.read_bytes())
        result = subprocess.run([sys.executable, str(product_cli(self.base, "workflow/ci.py")), "status",
            "--dir", str(self.base), "--issue-key", "TAP-123", "--repo", "tapdata/tapdata", "--pr", "1"],
            capture_output=True, text=True)
        self.assertEqual(4, result.returncode)
        self.assertEqual("", result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        valid["history"].append({"verdict": "failure"})
        raw = json.dumps(valid).encode()
        path.write_bytes(raw)
        self.assertEqual(valid, ci.load_state(self.base, "TAP-123", "1", "tapdata/tapdata"))
        self.assertEqual([valid], ci.current_states(self.base, self.task))
        self.assertEqual(raw, path.read_bytes())

    def test_pr_ready_selects_ci_by_repository_and_current_pr(self):
        repository = {"repository": "org/repo", "pull_request": "2"}
        current = {"repository": "org/repo", "pr": "2", "history": [{"verdict": "success", "head": "a" * 40}]}
        old = {"repository": "org/repo", "pr": "1", "history": [{"verdict": "failure", "head": "b" * 40}]}
        other = {"repository": "other/repo", "pr": "2", "history": [{"verdict": "failure", "head": "b" * 40}]}
        with mock.patch.object(pr_ready, "local_head", return_value="a" * 40):
            for states in ([current, old, other], [other, old, current]):
                with mock.patch.object(ci, "current_states", return_value=states):
                    self.assertEqual([], pr_ready.ci_problems(self.base, {"repositories": [repository]}))
            old["history"] = [{"verdict": "success", "head": "a" * 40}]
            with mock.patch.object(ci, "current_states", return_value=[old, other]):
                self.assertIn("尚无当前 run", pr_ready.ci_problems(self.base, {"repositories": [repository]})[0])
            current["history"] = [{"verdict": "failure", "head": "a" * 40}]
            with mock.patch.object(ci, "current_states", return_value=[current, old]):
                self.assertIn("未全部明确成功", pr_ready.ci_problems(self.base, {"repositories": [repository]})[0])

    def test_ci_update_invalidates_affected_repo_only(self):
        self.plan(); self.plan("case-b", repo="tapdata/tapdata-manager")
        for key in ("case-a", "case-b"):
            self.select(key); self.execute(key); self.decide(key)
        state = ci.load_state(self.base, "TAP-123", "1", "tapdata/tapdata")
        state["history"].append({"head": "new-sha", "verdict": "failure"})
        ci.save_state(self.base, "TAP-123", "1", state)
        self.assertFalse(self.view()["items"]["case-a"]["decision_valid"])
        self.assertTrue(self.view()["items"]["case-b"]["decision_valid"])

    def test_gate_intent_consumption_preserves_unicode_event_content(self):
        engine = authorization.engine
        directory = self.base / "intent-fixture"
        records = directory / "evidence"
        records.mkdir(parents=True)
        current = {"run_id": "fixture-run", "issue_key": "TAP-123"}
        (records / "jira-status-fixture.json").write_text(json.dumps({"run_id": "fixture-run",
            "attempts": {"a": {"outcome": "ready", "transition_id": "1"}}}))
        watermark = {"outcome": "ready", "issue_key": "TAP-123", "version": "v1", "issue_type_id": "1",
            "source_ref": "fixture", "logical_key": "agenticops_version", "write_mode": "overwrite",
            "field_id": "customfield_1", "payload_digest": "digest",
            "native_request": {"issue_key": "TAP-123", "fields": {"customfield_1": "v1"}}}
        (records / "jira-watermark-fixture.json").write_text(json.dumps({"run_id": "fixture-run", "watermark": watermark}))
        for code in (0x85, 0x2028, 0x2029):
            events = [{"reason_code": "jira_status_intent_covered", "jira_transition_id": "1"},
                      {"reason_code": "jira_watermark_intent_covered", "jira_watermark_field": "customfield_1",
                       "jira_watermark_digest": "digest"}]
            for event in events:
                event.update(agentic_run_id="fixture-run", note="a" + chr(code) + "b")
            (records / "events.jsonl").write_bytes(("\r\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\r\n").encode())
            with mock.patch.object(engine, "current_task", return_value=current):
                self.assertEqual("consumed", engine.jira_status_intent(directory, "1"))
                self.assertEqual("consumed", engine.jira_watermark_intent(directory, "TAP-123", "customfield_1", "digest"))
            for event in events:
                event["agentic_run_id"] = "other-run"
            (records / "events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events))
            with mock.patch.object(engine, "current_task", return_value=current):
                self.assertEqual("matched", engine.jira_status_intent(directory, "1"))
                self.assertEqual("matched", engine.jira_watermark_intent(directory, "TAP-123", "customfield_1", "digest"))

    def test_gate_intents_fail_closed_on_unreadable_or_corrupt_events(self):
        engine = authorization.engine
        directory = self.base / "invalid-intent-fixture"
        records = directory / "evidence"
        records.mkdir(parents=True)
        current = {"run_id": "fixture-run", "issue_key": "TAP-123"}
        (records / "jira-status-fixture.json").write_text(json.dumps({"run_id": "fixture-run",
            "attempts": {"a": {"outcome": "ready", "transition_id": "1"}}}))
        watermark = {"outcome": "ready", "issue_key": "TAP-123", "version": "v1", "issue_type_id": "1",
            "source_ref": "fixture", "logical_key": "agenticops_version", "write_mode": "overwrite",
            "field_id": "customfield_1", "payload_digest": "digest",
            "native_request": {"issue_key": "TAP-123", "fields": {"customfield_1": "v1"}}}
        (records / "jira-watermark-fixture.json").write_text(json.dumps({"run_id": "fixture-run", "watermark": watermark}))
        path = records / "events.jsonl"
        def check(expected):
            with mock.patch.object(engine, "current_task", return_value=current):
                self.assertEqual(expected, engine.jira_status_intent(directory, "1"))
                self.assertEqual(expected, engine.jira_watermark_intent(directory, "TAP-123", "customfield_1", "digest"))
        check("matched")
        for raw in (b'{bad\n', b'null\n', b'[]\n', b'1\n', b'true\n', b'"event"\n', b'{}\n\xff'):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                check("missing")
                self.assertEqual(raw, path.read_bytes())
        path.write_bytes(b'{"reason_code":"jira_status_intent_covered","agentic_run_id":"fixture-run","jira_transition_id":"1"}\nnull\n')
        check("missing")
        path.write_bytes(b'\r\n{}\r\n')
        check("matched")
        original_open = Path.open
        def guarded_open(target, *args, **kwargs):
            if target == path:
                raise PermissionError("fixture")
            return original_open(target, *args, **kwargs)
        with mock.patch.object(Path, "open", guarded_open):
            check("missing")
        path.unlink()
        path.mkdir()
        check("missing")

    def test_gate_intents_reject_malformed_preparation_files(self):
        engine = authorization.engine
        directory = self.base / "preparation-fixture"
        records = directory / "evidence"
        records.mkdir(parents=True)
        current = {"run_id": "fixture-run", "issue_key": "TAP-123"}
        status = records / "jira-status-fixture.json"
        watermark = records / "jira-watermark-fixture.json"
        for raw in (b'null', b'[]', b'1', b'true', b'"state"', b'{bad', b'\xff'):
            with self.subTest(raw=raw):
                for path in (status, watermark):
                    path.write_bytes(raw)
                with mock.patch.object(engine, "current_task", return_value=current):
                    self.assertEqual("missing", engine.jira_status_intent(directory, "1"))
                    self.assertEqual("missing", engine.jira_watermark_intent(directory, "TAP-123", "customfield_1", "digest"))
                self.assertEqual(raw, status.read_bytes())
                self.assertEqual(raw, watermark.read_bytes())
        (directory / "current-task.json").write_bytes(b'\xff')
        self.assertIsNone(engine.current_task(directory))
        valid = {"outcome": "ready", "issue_key": "TAP-123", "version": "v1", "issue_type_id": "1",
            "source_ref": "fixture", "logical_key": "agenticops_version", "write_mode": "overwrite",
            "field_id": "customfield_1", "payload_digest": "digest",
            "native_request": {"issue_key": "TAP-123", "fields": {"customfield_1": "v1"}}}
        (records / "jira-watermark-valid.json").write_text(json.dumps({"run_id": "fixture-run", "watermark": valid}))
        with mock.patch.object(engine, "current_task", return_value=current):
            self.assertEqual("matched", engine.jira_watermark_intent(directory, "TAP-123", "customfield_1", "digest"))

    def test_evidence_ci_summary_preserves_repository_revision_and_time(self):
        states = [
            {"repository": "owner/first", "pr": "42", "history": [
                {"verdict": "failure", "head": "c" * 40, "ts": "old"},
                {"verdict": "success", "head": "a" * 40, "ts": "2026-09-29T10:00:00+0800"}]},
            {"repository": "owner/second", "pr": "42", "history": [
                {"verdict": "failure", "head": "b" * 40, "ts": "2026-09-30T10:00:00+0800"}]},
            {"repository": "owner/third", "pr": "43", "history": []},
        ]
        before = copy.deepcopy(states)
        summary = evidence.build_summary(None, None, [], states, {})
        lines = [line for line in summary.splitlines() if line.startswith("*CI")]
        self.assertEqual(3, len(lines))
        for line, state in zip(lines[:2], states[:2]):
            latest = state["history"][-1]
            for value in (state["repository"], "#42", latest["verdict"], latest["head"], latest["ts"]):
                self.assertIn(value, line)
        self.assertNotIn("c" * 40, summary)
        self.assertIn("owner/third", lines[2])
        self.assertIn("无记录", lines[2])
        self.assertIn("未知", lines[2])
        self.assertEqual(before, states)

    def test_evidence_jsonl_preserves_unicode_separators_inside_strings(self):
        path = task_store.events_path(self.base, "TAP-123")
        events = [{"decision": "allow", "note": "a" + chr(code) + "b"}
                  for code in (0x85, 0x2028, 0x2029)]
        raw = "\r\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\r\n\r\n"
        path.write_bytes(raw.encode("utf-8"))
        self.assertEqual(events, evidence.load_events(path))
        self.assertEqual(raw.encode("utf-8"), path.read_bytes())

    def test_evidence_rejects_non_object_events_without_partial_output(self):
        path = task_store.events_path(self.base, "TAP-123")
        for value in (None, [], "private-fixture-event", 1, True):
            with self.subTest(value=value):
                raw = '{"decision":"allow"}\n' + json.dumps(value) + '\n'
                path.write_text(raw)
                with self.assertRaisesRegex(ValueError, "JSON 对象"):
                    evidence.load_events(path)
                result = subprocess.run([sys.executable, str(product_cli(self.base, 'workflow/evidence.py')),
                    '--dir', str(self.base), '--issue-key', 'TAP-123'], capture_output=True, text=True)
                self.assertEqual(4, result.returncode)
                self.assertEqual('', result.stdout)
                self.assertNotIn('Traceback', result.stderr)
                self.assertNotIn('private-fixture-event', result.stderr)
                self.assertEqual(raw, path.read_text())
        path.write_text('\n{"decision":"allow"}\n\n')
        self.assertEqual([{"decision": "allow"}], evidence.load_events(path))
        path.unlink()
        self.assertEqual([], evidence.load_events(path))

    def test_ci_budget_resumes_same_identity_and_keeps_original_result(self):
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", repo="tapdata/tapdata", pr="84",
            interval=1, start_timeout=0, finish_timeout=0, expected_run_id=self.task["run_id"])
        checks = [{"name": "unit", "status": "IN_PROGRESS", "detailsUrl": "fixture:run/42/attempt/1"}, None, 17]
        out = io.StringIO()
        with mock.patch.object(ci, "fetch_rollup", return_value=(checks, "a" * 40)), \
             mock.patch.object(ci.time, "monotonic", side_effect=[0, 1, 2, 3]), contextlib.redirect_stdout(out):
            self.assertEqual(5, ci.cmd_watch(args))
        pending = json.loads(out.getvalue().splitlines()[-1])
        self.assertEqual("pending", pending["outcome"])
        self.assertEqual(self.task["run_id"], pending["resume"]["expected_run_id"])
        self.assertEqual(checks[0]["detailsUrl"], pending["checks"][0]["detailsUrl"])
        self.assertEqual(["unknown", "unknown"], [row["state"] for row in pending["checks"][1:]])
        success = dict(checks[0], status="COMPLETED", conclusion="SUCCESS")
        with mock.patch.object(ci, "fetch_rollup", return_value=([success], "a" * 40)):
            self.assertEqual(0, ci.cmd_watch(args))
        state = ci.load_state(self.base, "TAP-123", "84", args.repo)
        self.assertEqual(["finish_timeout", "success"], [row["verdict"] for row in state["history"]])
        self.assertEqual(checks, state["history"][0]["checks"])

    def test_ci_head_change_resets_pending_age_and_unchanged_poll_is_quiet(self):
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", repo="tapdata/tapdata", pr="85",
            interval=1, start_timeout=300, finish_timeout=10, expected_run_id=self.task["run_id"])
        pending = [{"name": "unit", "status": "IN_PROGRESS"}]
        success = [{"name": "unit", "conclusion": "SUCCESS"}]
        for rows, ticks, count in (
            ([(pending, "a" * 40), (pending, "b" * 40), (success, "b" * 40)], [0, 1, 2, 3, 20, 21, 22, 23], 3),
            ([(pending, "b" * 40), (pending, "b" * 40), (success, "b" * 40)], [0, 1, 2, 3, 4, 5, 6], 2)):
            out = io.StringIO()
            with mock.patch.object(ci, "fetch_rollup", side_effect=rows), \
                 mock.patch.object(ci.time, "monotonic", side_effect=ticks), \
                 mock.patch.object(ci.time, "sleep"), contextlib.redirect_stdout(out):
                self.assertEqual(0, ci.cmd_watch(args))
            self.assertEqual(count, sum(line.startswith("[") for line in out.getvalue().splitlines()))
        self.assertEqual("b" * 40, ci.load_state(self.base, "TAP-123", "85", args.repo)["history"][-1]["head"])

    def test_ci_timeouts_use_monotonic_clock_and_keep_audit_timestamp(self):
        for pr, checks, ticks, verdict in (
                ("81", [], [100, 401], "start_timeout"),
                ("82", [{"status": "IN_PROGRESS"}], [100, 101, 102, 102, 703, 704], "finish_timeout")):
            args = SimpleNamespace(dir=self.base, issue_key="TAP-123", repo="tapdata/tapdata", pr=pr,
                interval=1, start_timeout=300, finish_timeout=600, expected_run_id=self.task["run_id"])
            clock = SimpleNamespace(monotonic=mock.Mock(side_effect=ticks),
                time=mock.Mock(side_effect=AssertionError("wall clock must not measure duration")),
                sleep=mock.Mock(), strftime=mock.Mock(return_value="2026-09-21T00:00:00+0800"))
            with self.subTest(verdict=verdict), mock.patch.object(ci, "time", clock), mock.patch.object(
                    ci, "fetch_rollup", return_value=(checks, "a" * 40)):
                self.assertEqual(5, ci.cmd_watch(args))
            record = ci.load_state(self.base, "TAP-123", pr, args.repo)["history"][-1]
            self.assertEqual(verdict, record["verdict"])
            self.assertEqual("2026-09-21T00:00:00+0800", record["ts"])
            clock.time.assert_not_called()

    def test_ci_rollup_validates_external_shape_and_revision(self):
        for value in ([], None, {"statusCheckRollup": False, "headRefOid": "a" * 40},
                      {"statusCheckRollup": {}, "headRefOid": "a" * 40},
                      {"statusCheckRollup": [], "headRefOid": "short"},
                      {"statusCheckRollup": [], "headRefOid": ["a" * 40]}):
            with self.subTest(value=value), mock.patch.object(ci.subprocess, "run", return_value=
                    SimpleNamespace(returncode=0, stdout=json.dumps(value))):
                with self.assertRaises(RuntimeError):
                    ci.fetch_rollup("owner/repo", "1")
        for head in ("a" * 40, "b" * 64):
            for checks in (None, [], [{"state": "SUCCESS"}]):
                with mock.patch.object(ci.subprocess, "run", return_value=SimpleNamespace(
                        returncode=0, stdout=json.dumps({"headRefOid": head, "statusCheckRollup": checks}))):
                    self.assertEqual((checks or [], head), ci.fetch_rollup("owner/repo", "1"))

    def test_ci_watch_validates_budget_before_reading_or_querying(self):
        for name in ("interval", "start_timeout", "finish_timeout"):
            invalid = (-1, True, 1.5, float("inf"), None) + ((0,) if name == "interval" else ())
            for value in invalid:
                args = SimpleNamespace(interval=1, start_timeout=0, finish_timeout=0)
                setattr(args, name, value)
                with self.subTest(name=name, value=value), mock.patch.object(ci, "fetch_rollup") as fetch:
                    with mock.patch.object(ci.task_store, "resolve_active_issue") as resolve:
                        with self.assertRaisesRegex(ValueError, name.replace("_", "-")):
                            ci.cmd_watch(args)
                        resolve.assert_not_called()
                    fetch.assert_not_called()
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", repo="tapdata/tapdata", pr="8",
            interval=1, start_timeout=0, finish_timeout=0, expected_run_id=self.task["run_id"])
        with mock.patch.object(ci, "fetch_rollup", return_value=([], "a" * 40)), mock.patch.object(
                ci.time, "monotonic", side_effect=[10, 11]), mock.patch.object(ci.time, "sleep") as sleep:
            self.assertEqual(5, ci.cmd_watch(args))
            sleep.assert_not_called()
        self.assertEqual("start_timeout", ci.load_state(self.base, "TAP-123", "8", args.repo)["history"][-1]["verdict"])

    def test_watch_invalid_response_does_not_write_observation(self):
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", repo="tapdata/tapdata", pr="8",
                               interval=1, start_timeout=0, finish_timeout=0, expected_run_id=self.task["run_id"])
        with mock.patch.object(ci.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout='[]')):
            self.assertEqual(4, ci.cmd_watch(args))
        self.assertFalse(ci.state_path(self.base, "TAP-123", "8", args.repo).exists())

    def test_watch_records_unknown_as_handoff_and_preserves_raw_checks(self):
        args = SimpleNamespace(dir=self.base, issue_key="TAP-123", repo="tapdata/tapdata", pr="8",
                               interval=1, start_timeout=0, finish_timeout=0, expected_run_id=self.task["run_id"])
        checks = [{"name": "integration", "status": "COMPLETED", "conclusion": ""}]
        with mock.patch.object(ci, "fetch_rollup", return_value=(checks, "known-sha")):
            self.assertEqual(ci.cmd_watch(args), 3)
        state = ci.load_state(self.base, "TAP-123", "8", args.repo)
        self.assertEqual(state["history"][-1]["verdict"], "unknown")
        self.assertEqual(state["history"][-1]["checks"], checks)
        for checks in ([{"state": 1}], {"state": "SUCCESS"}):
            self.assertEqual(ci.classify(checks)[0], "unknown")

    def test_manual_retains_local_evidence_contract(self):
        for key, method, origin in (("manual", "manual", "manual"),):
            self.plan(key, method); self.select(key)
            with self.assertRaisesRegex(ValueError, "来源"):
                self.execute(key, origin="local_maven")
            self.execute(key, origin=origin); self.decide(key)
        self.checkpoint("q4-acceptance")

    def taptest_snapshot(self, status="Tests Passed"):
        return {"run_id": self.task["run_id"], "source_ref": "fixture:jira-snapshot", "observed_at": proof()["at"],
                "issue": {"key": "TAP-123", "fields": {"status": {"name": "In Progress"}, "issuelinks": [
                    {"type": {"outward": "is tested by"}, "outwardIssue": {"key": "TAP-T1", "fields": {"issuetype": {"name": "Test"}}}}]}},
                "linked_test_details": [{"key": "TAP-T1", "test_type": "TapTest", "case_version": "updated:2", "updated": proof()["at"],
                                          "source_ref": "fixture:TAP-T1", "status": {"name": status}}]}

    def taptest_plan(self, checkpoint=None):
        self.plan(method="taptest", checkpoint=checkpoint)
        plan = self.view()["items"]["case-a"]["plan"]
        plan.update(case_ref="TAP-T1", target_revision="pending")
        self.apply("item", {"plan": plan, "reason": "已关联测试任务"})
        self.select(); self.checkpoint("q1-intake"); self.checkpoint("q2-plan")

    def rename_acceptance_checkpoint(self):
        path = self.product / "projects/tapdata/quality.json"
        path.write_text(path.read_text().replace('"q4-acceptance"', '"acceptance"'))

    def test_configured_acceptance_checkpoint_for_status_evidence(self):
        from workflow import jira_status, jira_tests
        self.rename_acceptance_checkpoint()
        self.taptest_plan(checkpoint="acceptance")
        snapshot = self.taptest_snapshot()
        # An existing status event may include unrelated link metadata without a type.
        snapshot["issue"]["fields"]["issuelinks"].append({"type": {"outward": "relates to"},
                                                       "outwardIssue": {"key": "TAP-456"}})
        self.apply("jira_status", {"snapshot": snapshot})
        self.automatic_checkpoint()
        view = self.view()
        self.assertEqual(view["checkpoints"]["acceptance"]["mode"], "jira_status")
        self.assertTrue(view["checkpoints"]["acceptance"]["reviewed"])
        self.assertEqual(quality.advance_problems(self.base, self.task, "ci_validation"), [])
        self.assertTrue(jira_status.tests_passed_ready(self.base, self.task, snapshot)[0])
        rules = quality.config(self.base, self.task)
        tests = jira_tests.linked_tests(snapshot, "TAP-123", rules)[1]
        self.assertEqual(pr_ready.linked_test_confirmation_problems(self.base, self.task, rules, tests), [])
        self.assertEqual(pr_ready.quality_problems(self.base, self.task, rules, snapshot), [])

    def test_only_withdrawn_linked_test_is_removed_from_live_acceptance(self):
        from workflow import jira_status, jira_tests
        self.taptest_plan()
        optional = "tapdata/tapdata-manager"
        retired = self.plan("optional-case", method="manual", repo=optional)
        self.apply("item", {"plan": dict(retired, case_ref="TAP-T2"), "reason": "独立测试验收"})
        current = task_store.read_task(self.base)
        current.pop("repositories")
        binding = current["task_repositories"].pop(optional)
        current["history"].append({"event": "replan", "decision_ref": "fixture:withdraw",
                                   "withdrawn": {optional: {"binding": binding, "pull_requests": []}}})
        current["facts"]["fix_plan"]["test_links"] = current["facts"]["fix_plan"]["test_links"][:1]
        task_store.write_task(self.base, current)
        self.task = task_store.read_task(self.base)
        self.select(); self.checkpoint("q1-intake"); self.checkpoint("q2-plan")
        snapshot = self.taptest_snapshot()
        links = snapshot["issue"]["fields"]["issuelinks"]
        retired_link = copy.deepcopy(links[0])
        retired_link["outwardIssue"]["key"] = "TAP-T2"
        links.append(retired_link)
        # 已撤回仓的关联 Test 无需重新读取 Details。
        self.apply("jira_status", {"snapshot": snapshot})
        self.automatic_checkpoint()
        rules = quality.config(self.base, self.task)
        self.assertTrue(jira_status.tests_passed_ready(self.base, self.task, snapshot)[0])
        self.assertEqual([], pr_ready.quality_problems(self.base, self.task, rules, snapshot))
        archived_keys = jira_tests.withdrawn_test_ownership(self.base, self.task)[optional]
        self.assertEqual(["TAP-T2"], archived_keys)
        restored = dict(self.task, run_id="TAP-123-00000002", history=[])
        archived = {"disposition": "withdrawn", "jira_test_keys": archived_keys,
                    "baseline_sha": restored["engineering_baseline"]["repositories"][optional]["commit_sha"]}
        restored["facts"] = dict(restored["facts"], handoff_resume={"repositories": {optional: archived}})
        problems, tests, _ = jira_tests.acceptance_tests(self.base, restored, snapshot, rules)
        self.assertEqual([], problems)
        self.assertEqual(["TAP-T1"], [test["key"] for test in tests])
        self.assertEqual(["TAP-T2"], quality.context(self.base, restored)["withdrawn_test_keys"])
        # 新 run 明确登记该仓时，历史撤回不能继续过滤它的用例。
        active_again = dict(restored, task_repositories=dict(restored["task_repositories"], **{optional: binding}))
        problems, _, _ = jira_tests.acceptance_tests(self.base, active_again, snapshot, rules)
        self.assertTrue(any("TAP-T2" in problem for problem in problems))
        links.pop(0)
        self.assertEqual([], jira_tests.acceptance_tests(self.base, self.task, snapshot, rules)[1])
        self.assertFalse(jira_status.tests_passed_ready(self.base, self.task, snapshot)[0])
        shared = dict(retired, id="shared-case", repository="tapdata/tapdata", case_ref="TAP-T2")
        self.apply("item", {"plan": shared, "reason": "主仓也需要此用例"})
        snapshot["linked_test_details"].append(dict(snapshot["linked_test_details"][0], key="TAP-T2", test_type="Manual"))
        problems, tests, _ = jira_tests.acceptance_tests(self.base, self.task, snapshot, rules)
        self.assertEqual([], problems)
        self.assertEqual(["TAP-T2"], [test["key"] for test in tests])

    def test_joint_linked_test_remains_in_scope_when_execution_repository_is_withdrawn(self):
        from workflow import jira_tests

        main, optional = "tapdata/tapdata", "tapdata/tapdata-manager"
        joint = self.plan("joint-case", method="manual", repo=optional)
        self.apply("item", {"plan": dict(joint, case_ref="TAP-T1"), "reason": "配套仓执行双仓验收"})
        current = task_store.read_task(self.base)
        current.pop("repositories")
        current["history"].append({"event": "replan", "decision_ref": "fixture:joint",
            "jira_test_coverage": {"TAP-T1": [main, optional]},
            "request": {"impact": {"items": ["joint-case"], "cross_repository_checks": {"joint-case": [main, optional]}}}})
        binding = current["task_repositories"].pop(optional)
        current["history"].append({"event": "replan", "decision_ref": "fixture:withdraw",
            "ts": proof()["at"], "withdrawn": {optional: {"binding": binding, "pull_requests": []}}})
        task_store.write_task(self.base, current)
        self.task = task_store.read_task(self.base)
        rules = quality.config(self.base, self.task)
        snapshot = self.taptest_snapshot()
        snapshot["linked_test_details"][0]["test_type"] = "Manual"
        self.assertEqual({}, jira_tests.withdrawn_test_ownership(self.base, self.task))
        problems, tests, _ = jira_tests.acceptance_tests(self.base, self.task, snapshot, rules)
        self.assertEqual([], problems)
        self.assertEqual(["TAP-T1"], [row["key"] for row in tests])
        self.assertTrue(jira_tests.confirmation_problems(self.view(), tests, rules))
        status = self.taptest_snapshot()
        stale = dict(status, observed_at="2026-01-01T00:00:00+00:00")
        problems, _, _ = jira_tests.acceptance_tests(self.base, self.task, stale, rules)
        self.assertTrue(any("TAP-T1" in problem and "撤回后" in problem for problem in problems), problems)
        self.assertEqual([], jira_tests.acceptance_tests(self.base, self.task, status, rules)[0])

    def test_retained_shared_taptest_requires_readback_after_other_repository_withdraws(self):
        from workflow import jira_tests

        optional = "tapdata/tapdata-manager"
        self.taptest_plan()
        other = self.plan("optional-case", method="taptest", repo=optional)
        self.apply("item", {"plan": dict(other, case_ref="TAP-T1"), "reason": "配套仓共用同一 Jira Test"})
        self.apply("jira_status", {"snapshot": self.taptest_snapshot()})
        current = task_store.read_task(self.base)
        current.pop("repositories")
        binding = current["task_repositories"].pop(optional)
        current["history"].append({"event": "replan", "decision_ref": "fixture:withdraw", "ts": proof()["at"],
            "request": {"impact": {"items": ["optional-case"]}},
            "withdrawn": {optional: {"binding": binding, "pull_requests": []}}})
        current["facts"]["fix_plan"]["test_links"] = current["facts"]["fix_plan"]["test_links"][:1]
        task_store.write_task(self.base, current)
        self.task = task_store.read_task(self.base)
        self.select()
        self.checkpoint("q1-intake")
        self.checkpoint("q2-plan")
        self.assertFalse(self.view()["items"]["case-a"]["jira_status"]["passed"])
        with self.assertRaisesRegex(ValueError, "Jira 通过状态回读"):
            self.automatic_checkpoint()
        future = dict(self.taptest_snapshot(), observed_at=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
        rules = quality.config(self.base, self.task)
        problems, _, _ = jira_tests.acceptance_tests(self.base, self.task, future, rules)
        self.assertTrue(any("TAP-T1" in problem and "撤回后" in problem for problem in problems), problems)
        with self.assertRaisesRegex(ValueError, "晚于接收时间"):
            self.apply("jira_status", {"snapshot": future})
        self.apply("jira_status", {"snapshot": self.taptest_snapshot()})
        checkpoints = self.automatic_checkpoint()["checkpoints"]
        self.assertTrue(checkpoints["q3-draft"]["reviewed"])
        self.assertTrue(checkpoints["q4-acceptance"]["reviewed"])

    def test_withdrawn_test_ownership_survives_reusing_item_id_with_other_dependencies(self):
        from workflow import jira_tests

        main, optional = "tapdata/tapdata", "tapdata/tapdata-manager"
        plan = self.plan("reused-case", method="manual", repo=optional)
        self.apply("item", {"plan": dict(plan, case_ref="TAP-T1"), "reason": "原配套仓独立检查"})
        current = task_store.read_task(self.base)
        current.pop("repositories")
        binding = current["task_repositories"].pop(optional)
        current["history"].append({"event": "replan", "decision_ref": "fixture:withdraw",
            "withdrawn": {optional: {"binding": binding, "pull_requests": []}}})
        task_store.write_task(self.base, current)
        self.task = task_store.read_task(self.base)
        self.apply("item", {"plan": dict(plan, repository=main, case_ref="TAP-T2"), "reason": "复用 ID 登记主仓检查"})
        current = task_store.read_task(self.base)
        current["history"].append({"event": "replan", "decision_ref": "fixture:joint",
            "jira_test_coverage": {"TAP-T2": [main, "tapdata/tapdata-common-lib"]},
            "request": {"impact": {"items": [plan["id"]], "cross_repository_checks": {
                plan["id"]: [main, "tapdata/tapdata-common-lib"]}}}})
        self.assertEqual({optional: ["TAP-T1"]}, jira_tests.withdrawn_test_ownership(self.base, current))

    def test_legacy_joint_test_remains_managed_after_the_plan_changes_case_ref(self):
        from workflow import jira_tests

        main, optional = "tapdata/tapdata", "tapdata/tapdata-manager"
        plan = self.plan("legacy-joint", method="manual", repo=optional)
        self.apply("item", {"plan": dict(plan, case_ref="TAP-T1"), "reason": "旧版原始用例"})
        current = task_store.read_task(self.base)
        dependencies = {plan["id"]: [main, optional]}
        current["history"].append({"event": "replan", "decision_ref": "fixture:legacy",
            "request": {"impact": {"cross_repository_checks": dependencies}}})
        current["replan"] = {"item_dependencies": dependencies}
        task_store.write_task(self.base, current)
        self.task = task_store.read_task(self.base)
        self.apply("item", {"plan": dict(plan, case_ref="TAP-T2"), "reason": "改用另一用例"})
        current = task_store.read_task(self.base)
        current.pop("repositories")
        binding = current["task_repositories"].pop(optional)
        current["history"].append({"event": "replan", "decision_ref": "fixture:withdraw",
            "jira_test_coverage": {"TAP-T2": [main, optional]},
            "withdrawn": {optional: {"binding": binding, "pull_requests": []}}})
        self.assertEqual({}, jira_tests.withdrawn_test_ownership(self.base, current))

    def test_configured_acceptance_checkpoint_for_manual_evidence(self):
        from workflow import jira_status, jira_tests
        self.rename_acceptance_checkpoint()
        plan = self.plan(method="manual", checkpoint="acceptance")
        plan.update(case_ref="TAP-T1", case_version="updated:2")
        self.apply("item", {"plan": plan, "reason": "自定义项目验收点"})
        self.select(); self.checkpoint("q1-intake"); self.checkpoint("q2-plan")
        self.execute(origin="manual"); self.decide(); self.automatic_checkpoint()
        self.checkpoint("acceptance")
        snapshot = self.taptest_snapshot()
        snapshot["linked_test_details"][0]["test_type"] = "Manual"
        rules = quality.config(self.base, self.task)
        tests = jira_tests.linked_tests(snapshot, "TAP-123", rules)[1]
        self.assertTrue(jira_status.tests_passed_ready(self.base, self.task, snapshot)[0])
        self.assertEqual(pr_ready.linked_test_confirmation_problems(self.base, self.task, rules, tests), [])
        self.assertEqual(pr_ready.quality_problems(self.base, self.task, rules, snapshot), [])
        self.assertTrue(jira_tests.confirmation_problems(self.view(), tests))  # 旧缺省不能借用新检查点。

    def test_invalid_or_early_linked_test_checkpoint_is_rejected(self):
        path = self.product / "projects/tapdata/quality.json"
        rules = json.loads(path.read_text())
        for checkpoint in (None, [], "missing", "q1-intake", "q3-draft"):
            with self.subTest(checkpoint=checkpoint):
                rules["tests_passed"]["checkpoint"] = checkpoint
                path.write_text(json.dumps(rules))
                with self.assertRaisesRegex(ValueError, "关联测试验收检查点"):
                    quality.config(self.base, self.task)

    def test_legacy_linked_test_events_replay_without_checkpoint_field(self):
        path = self.product / "projects/tapdata/quality.json"
        rules = json.loads(path.read_text())
        rules["tests_passed"].pop("checkpoint")
        path.write_text(json.dumps(rules))
        self.taptest_plan()
        self.apply("jira_status", {"snapshot": self.taptest_snapshot()})
        state = quality.load(self.base, self.task)
        before = quality.replay(state)
        rules["tests_passed"]["checkpoint"] = "q4-acceptance"
        path.write_text(json.dumps(rules))
        self.assertEqual(quality.replay(quality.load(self.base, self.task)), before)
        self.assertTrue(before["jira_assessment"]["tests"]["TAP-T1"]["passed"])

    def test_taptest_four_statuses_all_entrypoints_without_execution_or_accept(self):
        from workflow import jira_status, jira_tests
        self.taptest_plan()
        for status in ("Tests Passed", "PULL REQUEST SUBMITTED", "MERGED", "完成"):
            with self.subTest(status=status):
                snapshot = self.taptest_snapshot(status)
                self.apply("jira_status", {"snapshot": snapshot})
                self.automatic_checkpoint()
                view = self.view()
                self.assertEqual([], view["items"]["case-a"]["executions"])
                self.assertIsNone(view["items"]["case-a"]["decision"])
                self.assertEqual("jira_status", view["checkpoints"]["q4-acceptance"]["mode"])
                self.assertEqual([], quality.advance_problems(self.base, self.task, "ci_validation"))
                self.assertTrue(jira_status.tests_passed_ready(self.base, self.task, snapshot)[0])
                self.assertEqual([], pr_ready.quality_problems(self.base, self.task, quality.config(self.base, self.task), snapshot))
                tests = jira_tests.linked_tests(snapshot, "TAP-123", quality.config(self.base, self.task))[1]
                self.assertEqual([], jira_tests.confirmation_problems(view, tests))
        self.task["stage"] = "ci_validation"
        for index, repo in enumerate(self.task["repositories"]):
            repo["pull_request"] = str(index + 1)
        self.save_task()
        path = self.base / "taptest-jira.json"
        path.write_text(json.dumps(snapshot))
        result = pr_ready.check(self.base, "TAP-123", path)
        self.assertTrue(result["checks"]["linked_test_tasks"]["passed"])
        self.assertFalse(result["checks"]["pr_checks"]["passed"])
        with mock.patch.object(pr_ready, "local_head", return_value="a" * 40):
            for repo in self.task["repositories"]:
                state = ci.load_state(self.base, "TAP-123", repo["pull_request"], repo["repository"])
                state["history"].append({"head": "a" * 40, "verdict": "success"})
                ci.save_state(self.base, "TAP-123", repo["pull_request"], state)
            self.automatic_checkpoint()
            self.assertTrue(pr_ready.check(self.base, "TAP-123", path)["preflight_ready"])
            snapshot["linked_test_details"][0]["status"] = {"name": "Open"}
            path.write_text(json.dumps(snapshot))
            self.assertFalse(pr_ready.check(self.base, "TAP-123", path)["preflight_ready"])

    def test_taptest_old_report_preserved_code_drift_requires_readback_not_new_pass(self):
        self.taptest_plan()
        self.execute(origin="taptest", target_revision="a" * 40)
        prior = copy.deepcopy(self.view()["items"]["case-a"]["executions"])
        self.apply("jira_status", {"snapshot": self.taptest_snapshot()})
        original_context = quality.context
        def changed_context(base, task):
            ctx = original_context(base, task)
            ctx["repositories"]["tapdata/tapdata"]["live_revision"] = "b" * 40
            return ctx
        with mock.patch.object(quality, "context", side_effect=changed_context):
            self.assertFalse(self.view()["items"]["case-a"]["jira_status"]["passed"])
            self.apply("jira_status", {"snapshot": self.taptest_snapshot()})
            item = self.view()["items"]["case-a"]
        self.assertTrue(item["jira_status"]["passed"])
        self.assertEqual(prior, item["executions"])
        self.assertIsNone(item["decision"])
        self.assertIn("不证明", item["evidence_gap"])

    def test_taptest_made_independent_requires_fresh_scope_readback(self):
        from workflow import quality_write

        main, optional = "tapdata/tapdata", "tapdata/tapdata-manager"
        self.task["source_prepared"] = True
        self.task["replan"] = {"item_dependencies": {"case-a": [main, optional]}}
        with mock.patch.object(quality, "git_revision", return_value="a" * 40) as revision:
            self.save_task()
            self.taptest_plan()
            old_snapshot = self.taptest_snapshot()
            self.apply("jira_status", {"snapshot": old_snapshot})
            self.assertNotIn("jira_status", self.view()["items"]["case-a"])
            current = task_store.read_task(self.base)
            current.pop("repositories")
            binding = current["task_repositories"].pop(optional)
            current["history"].append({"event": "replan", "decision_ref": "fixture:withdraw",
                "ts": proof()["at"], "request": {"impact": {"items": ["case-a"],
                    "cross_repository_checks": {"case-a": []}}},
                "withdrawn": {optional: {"binding": binding, "pull_requests": []}}})
            current["replan"] = {"item_dependencies": {"case-a": []}, "item_revisions": {"case-a": "independent"}}
            task_store.write_task(self.base, current)
            self.task = task_store.read_task(self.base)
            self.select()
            self.checkpoint("q1-intake")
            self.checkpoint("q2-plan")
            self.assertFalse(self.view()["items"]["case-a"]["jira_status"]["passed"])
            self.apply("jira_status", {"snapshot": old_snapshot})
            self.assertFalse(self.view()["items"]["case-a"]["jira_status"]["passed"])
            self.apply("jira_status", {"snapshot": self.taptest_snapshot()})
            view = self.automatic_checkpoint()
            self.assertTrue(view["checkpoints"]["q3-draft"]["reviewed"])
            self.assertTrue(view["checkpoints"]["q4-acceptance"]["reviewed"])
            self.assertEqual([], view["items"]["case-a"]["executions"])
            self.assertIsNone(view["items"]["case-a"]["decision"])
            plan = dict(view["items"]["case-a"]["plan"], target_revision="a" * 40)
            self.apply("item", {"plan": plan, "reason": "记录实际运行版本"})
            self.execute(origin="taptest", execution_id="old-commit-pass", executed_at=proof()["at"])
            revision.return_value = "b" * 40
            view = self.apply("jira_status", {"snapshot": self.taptest_snapshot()})
            self.assertTrue(view["checkpoints"]["q4-acceptance"]["reviewed"])
            ctx = quality.context(self.base, self.task)
            model = quality.replay(quality.load(self.base, self.task), ctx)
            rules = quality.config(self.base, self.task)
            body = quality_write.checkpoint_body(model, "q4-acceptance", rules, ctx)
            self.assertNotIn("fixture:report/old-commit-pass", body)
            self.assertIn("fixture:TAP-T1", body)
            legacy = quality_write.checkpoint_body(model, "q4-acceptance", rules,
                                                   dict(ctx, execution_evidence_version=5))
            self.assertIn("fixture:report/old-commit-pass", legacy)

    def test_taptest_invalid_facts_pending_and_multiple_links_fail_closed(self):
        from workflow import jira_tests
        self.taptest_plan()
        for status in ("Open", "tests passed", "Done", ""):
            snapshot = self.taptest_snapshot(status)
            self.apply("jira_status", {"snapshot": snapshot})
            self.assertFalse(self.view()["checkpoints"]["q4-acceptance"]["reviewed"])
        for field in ("run_id", "observed_at", "source_ref"):
            snapshot = self.taptest_snapshot(); snapshot.pop(field)
            with self.assertRaises(ValueError):
                self.apply("jira_status", {"snapshot": snapshot})
        snapshot = self.taptest_snapshot()
        snapshot["issue"]["fields"]["issuelinks"][0]["type"]["outward"] = "relates to"
        with self.assertRaises(ValueError):
            self.apply("jira_status", {"snapshot": snapshot})
        snapshot = self.taptest_snapshot()
        link = copy.deepcopy(snapshot["issue"]["fields"]["issuelinks"][0]); link["outwardIssue"]["key"] = "TAP-T2"
        snapshot["issue"]["fields"]["issuelinks"].append(link)
        detail = dict(snapshot["linked_test_details"][0], key="TAP-T2", status={"name": "Open"})
        snapshot["linked_test_details"].append(detail)
        rules = quality.config(self.base, self.task)
        tests = jira_tests.linked_tests(snapshot, "TAP-123", rules)[1]
        self.assertTrue(jira_tests.confirmation_problems(self.view(), tests))

    def test_expired_checkpoint_and_missing_rules_fail_closed(self):
        cp = "q2-plan"
        decision = {"outcome": "defer", "reason": "仅用于过期检查", "owner": "tester", "follow_up": "重新验证",
                    "proof": dict(proof(), at="2020-01-01T00:00:00+00:00"), "deadline": "2020-01-02T00:00:00+00:00"}
        self.apply("checkpoint", {"checkpoint": cp, "digest": self.view()["checkpoints"][cp]["digest"], "decision": decision})
        self.assertTrue(any("到期" in p for p in quality.advance_problems(self.base, self.task, "implementation")))
        (self.base / "product/projects/tapdata/quality.json").unlink()
        with self.assertRaisesRegex(ValueError, "缺失"):
            quality.advance_problems(self.base, self.task, "pr_review")

    def test_quality_does_not_replace_authorization_or_green_gate(self):
        self.plan(); self.select(); self.checkpoint("q1-intake"); self.checkpoint("q2-plan")
        spec = quality.project_rules.load_admission(station=self.base)
        problems = task._check_advance(self.task, "implementation", self.base, spec)
        self.assertTrue(any("授权" in p for p in problems))
        self.execute(result="FAIL", kind="assertion")
        self.decide(outcome="accept_risk", owner="owner", follow_up="补充回归")
        self.checkpoint("q4-acceptance")
        self.publish_checkpoint("q4-acceptance")
        self.assertEqual(quality.advance_problems(self.base, self.task, "ci_validation"), [])

    def test_q3_is_automatic_only_after_all_confirmed_after_fix_evidence_passes(self):
        self.plan(checkpoint="q3-draft"); self.plan("case-b", "manual", checkpoint="q3-draft")
        self.select(); self.select("case-b")
        with self.assertRaisesRegex(ValueError, "首轮执行证据"):
            self.automatic_checkpoint()
        self.execute(); self.execute("case-b", origin="manual")
        view = self.automatic_checkpoint()
        checkpoint = view["checkpoints"]["q3-draft"]
        self.assertTrue(checkpoint["reviewed"])
        self.assertEqual(checkpoint["mode"], "automatic")
        self.assertEqual(checkpoint["outcome"], "observed")
        self.assertIsNone(view["items"]["case-a"]["decision"])
        self.assertIsNone(view["items"]["case-b"]["decision"])
        self.assertTrue(any("case-a 尚无有效处置" in p for p in view["checkpoints"]["q4-acceptance"]["problems"]))
        self.assertTrue(any("case-b 尚无有效处置" in p for p in view["checkpoints"]["q4-acceptance"]["problems"]))
        with self.assertRaisesRegex(ValueError, "自动记录"):
            self.checkpoint("q3-draft")
        self.publish_checkpoint("q3-draft")
        self.decide()
        self.assertTrue(self.view()["checkpoints"]["q3-draft"]["reviewed"])
        self.assertFalse(self.view()["checkpoints"]["q3-draft"]["published"])
        self.automatic_checkpoint()
        self.decide("case-b")
        self.assertTrue(self.view()["checkpoints"]["q3-draft"]["reviewed"])
        model = quality.replay(quality.load(self.base, self.task))
        ctx = quality.context(self.base, self.task)
        for revision in ("b" * 40, "a" * 40 + ":worktree:" + "b" * 64):
            ctx["repositories"]["tapdata/tapdata"]["live_revision"] = revision
            self.assertTrue(any("当前源码版本不一致" in p for p in quality.automatic_checkpoint_problems(
                model, "q3-draft", quality.config(self.base, self.task), ctx)))
        self.decide(outcome="rework", owner="tester", follow_up="补测")
        self.assertTrue(any("case-a 用户要求补测/返工" in p for p in self.view()["checkpoints"]["q3-draft"]["problems"]))
        self.execute(result="FAIL", execution_id="run-2", kind="assertion")
        self.assertFalse(self.view()["checkpoints"]["q3-draft"]["reviewed"])

    def test_live_code_change_invalidates_after_but_not_reproduction(self):
        self.task["repositories"] = self.task["repositories"][:1]
        repo = self.base / "source/tapdata/tapdata"; repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.test",
                        "commit", "-q", "--allow-empty", "-m", "fixture"], check=True)
        self.task["repositories"][0]["worktree"] = {"status": "prepared", "path": str(repo)}; self.save_task()
        sha = quality.git_revision(repo)
        plan = self.plan(); self.apply("item", {"plan": dict(plan, target_revision=sha), "reason": "绑定当前代码"})
        before = self.plan("before", before=True); self.select("before")
        self.execute("before", result="FAIL", kind="assertion"); self.decide("before")
        self.select(); self.execute(); self.decide()
        (repo / "changed.txt").write_text("changed")
        self.assertFalse(self.view()["items"]["case-a"]["decision_valid"])
        self.assertTrue(self.view()["items"]["before"]["decision_valid"])
        with self.assertRaisesRegex(ValueError, "本地代码"):
            self.decide()

    def test_sensitive_input_not_saved_and_broken_events_not_hidden(self):
        with self.assertRaisesRegex(ValueError, "敏感"):
            self.apply("draft", {"id": "summary", "body": "password=example-secret"})
        self.assertEqual(self.view()["revision"], 0)
        events = task_store.events_path(self.base, "TAP-123"); events.write_text('{bad\n')
        with self.assertRaises(ValueError): evidence.load_events(events)

    def reference_feature(self):
        """真实规范目录 + found 引用；不以 mock 代替源码引用核验。"""
        self.feature_profile()
        name = 'tapdata/tapdata'
        repo = self.base / 'source' / name
        repo.mkdir(parents=True)
        def git(*args):
            return subprocess.check_output(['git', '-C', str(repo), *args], stderr=subprocess.DEVNULL, text=True).strip()
        git('init'); git('config', 'user.name', 'Fixture'); git('config', 'user.email', 'fixture@example.invalid')
        git('remote', 'add', 'origin', 'https://github.com/' + name)
        (repo / 'module.py').write_text('value = 1\n')
        git('add', '.'); git('commit', '-qm', 'fixture')
        sha = git('rev-parse', 'HEAD')
        self.task['repositories'][0]['worktree'] = {'status': 'prepared', 'path': str(repo)}
        plan = self.task['facts']['implementation_plan']
        plan.update(feature_review(self.task['facts']['acceptance_criteria'], name, 'module', 'case-a'))
        plan['reference_implementations'] = [{'status': 'found', 'repository': name,
            'path': 'module.py', 'source_revision': sha, 'difference': '扩展目标行为'}]
        rules = json.loads(self.profile_path.read_text())
        rules['plan_contract']['review'] = json.loads((ROOT / 'projects/tapdata/quality-feature.json').read_text())['plan_contract']['review']
        self.profile_path.write_text(json.dumps(rules))
        self.save_task()
        item = self.view()['items']['case-a']['plan']
        self.apply('item', {'plan': dict(item, target_revision=sha), 'reason': '绑定真实夹具提交'})
        self.select()
        return repo

    def test_all_checkpoints_and_publications_exclude_generated_home_paths(self):
        from workflow import station_source
        for feature in (False, True):
            for home in ('/Users/fixture/station', '/home/fixture/station'):
                with self.subTest(feature=feature, home=home):
                    case = QualityTests('test_sensitive_input_not_saved_and_broken_events_not_hidden')
                    case.setUp()
                    try:
                        if feature:
                            case.feature_profile()
                        else:
                            case.plan()
                        for repo in case.task['repositories']:
                            repo['worktree'] = {'status': 'prepared', 'path': home + '/source/' + repo['repository']}
                        case.save_task()
                        # 目录形态注入定位边界，Git 指纹已由独立真实仓库测试覆盖。
                        with mock.patch.object(station_source, 'repository_path', side_effect=lambda base, name: Path(home) / 'source' / name), \
                             mock.patch.object(quality, 'git_revision', return_value='a' * 40):
                            case.select()
                            case.checkpoint('q1-intake', outcome='not_applicable')
                            case.checkpoint('q2-plan')
                            case.execute(); case.automatic_checkpoint(); case.decide()
                            for point in ('q4-acceptance', 'q5-review', 'q6-delivery'):
                                case.checkpoint(point)
                            from workflow import external_sync
                            pending = external_sync.actions(case.base, case.task)['sync_actions']
                            points = {row['checkpoint']: row for row in pending if row.get('kind') in ('checkpoint_comment', 'publication_review')}
                            for point, view in case.view()['checkpoints'].items():
                                self.assertEqual(points[point]['body'], view['publication_body'])
                            published = {}
                            for point, view in case.view()['checkpoints'].items():
                                body = view['publication_body']
                                if body not in published:
                                    case.publish_checkpoint(point)
                                    published[body] = point
                                else:
                                    case.apply('publication_decision', {'checkpoint': point,
                                        'snapshot': view['publication_snapshot'], 'publication_id': published[body],
                                        'reason': '同轮相同事实已经发布', 'source_ref': 'fixture:merged'})
                            self.assertFalse(any(row['kind'] == 'checkpoint_comment' for row in external_sync.actions(case.base, case.task)['sync_actions']))
                            self.assertTrue(all(v['reviewed'] for v in case.view()['checkpoints'].values()))
                        saved = quality.state_path(case.base, case.task).read_text()
                        self.assertNotIn('source_path', saved)
                        self.assertNotIn(home, saved)
                    finally:
                        case.doCleanups()

    def test_reference_replay_does_not_access_git_or_old_absolute_paths(self):
        self.reference_feature()
        self.checkpoint('q1-intake'); self.checkpoint('q2-plan')
        self.publish_checkpoint('q2-plan')
        state = quality.load(self.base, self.task)
        expected = quality.replay(state)
        # 历史记录可含旧内部字段，但不能用其重新定位或核验当前磁盘。
        old = copy.deepcopy(state)
        for event in old['events']:
            event['context']['repositories']['tapdata/tapdata']['source_path'] = '/Users/old/source/tapdata/tapdata'
        with mock.patch('workflow.plan_review.subprocess.run', side_effect=AssertionError('历史不能查 Git')):
            self.assertEqual(expected, quality.replay(old))
        self.assertNotIn('source_path', quality.state_path(self.base, self.task).read_text())

    def test_reference_runtime_failures_do_not_block_q1_or_comment_readback(self):
        from workflow import station_source
        self.reference_feature()
        self.checkpoint('q1-intake'); self.checkpoint('q2-plan')
        record = self.publication()
        before_digest = self.view()['checkpoints']['q2-plan']['digest']
        with mock.patch.object(station_source, 'identity', side_effect=subprocess.TimeoutExpired('git', 30)), \
             mock.patch.object(quality, 'git_revision', side_effect=OSError('private diagnostic')):
            current = self.view()
            q2 = current['checkpoints']['q2-plan']
            self.assertEqual(before_digest, q2['digest'])
            self.assertFalse(q2['reviewed'])
            self.assertNotIn('publication_body', q2)
            self.assertEqual('tool_failure', q2['source_issues'][0]['category'])
            with self.assertRaises(ValueError): self.checkpoint('q2-plan')
            with self.assertRaises(ValueError): quality.q2_digest(self.base, self.task)
            args = SimpleNamespace(dir=self.base, issue_key='TAP-123', expected_run_id=self.task['run_id'],
                                   agent_id='fixture', plan_version='v1', ttl_hours=8)
            self.assertEqual(2, authorization.cmd_grant(args))
            self.assertFalse(task_store.authorization_path(self.base, 'TAP-123').exists())
            self.assertTrue(quality.advance_problems(self.base, self.task, 'implementation'))
            self.checkpoint('q1-intake')
            self.apply('receipt', {'id': 'summary', 'operation_id': record['operation_id'], 'result': 'unknown'})
            result = self.apply('readback', {'id': 'summary', 'operation_id': record['operation_id'],
                'site': record['site'], 'issue_key': 'TAP-123', 'comment_id': '100', 'body': record['body'], 'source_ref': 'fixture:jira/100'})
            self.assertEqual('verified', result['publications']['summary']['status'])
        self.assertTrue(self.view()['checkpoints']['q2-plan']['reviewed'])

    def test_reference_identity_and_evidence_fail_closed_without_diagnostic_leaks(self):
        from workflow import plan_review, station_source
        repo = self.reference_feature()
        rules = quality.config(self.base, self.task)
        for change in ('missing_repo', 'unprepared', 'missing_file', 'bad_sha', 'absolute', 'traversal', 'unregistered'):
            candidate = copy.deepcopy(self.task)
            row = candidate['facts']['implementation_plan']['reference_implementations'][0]
            if change == 'missing_repo': candidate['engineering_baseline']['repositories'] = {}
            elif change == 'unprepared': candidate['repositories'][0]['worktree'] = None
            elif change == 'missing_file': row['path'] = 'missing.py'
            elif change == 'bad_sha': row['source_revision'] = '0' * 40
            elif change == 'absolute': row['path'] = '/Users/fixture/private.txt'
            elif change == 'traversal': row['path'] = '../private.txt'
            else: row['repository'] = 'foreign/repo'
            with self.subTest(change=change):
                issues = plan_review.source_issues(self.base, candidate, rules)
                self.assertTrue(issues)
                self.assertNotIn('/Users/', json.dumps(issues))
        subprocess.run(['git', '-C', str(repo), 'remote', 'set-url', 'origin', 'https://github.com/foreign/repo'], check=True)
        self.assertTrue(plan_review.source_issues(self.base, self.task, rules))
        subprocess.run(['git', '-C', str(repo), 'remote', 'set-url', 'origin', 'https://github.com/tapdata/tapdata'], check=True)
        moved = repo.with_name('saved-source'); repo.rename(moved); repo.symlink_to(moved, target_is_directory=True)
        self.assertTrue(plan_review.source_issues(self.base, self.task, rules))
        repo.unlink(); moved.rename(repo)
        for error in (FileNotFoundError('/Users/private/tool'), ValueError('Git 操作超时（private）')):
            with mock.patch.object(station_source, 'identity', side_effect=error):
                issues = plan_review.source_issues(self.base, self.task, rules)
                self.assertEqual('tool_failure', issues[0]['category'])
                self.assertNotIn('private', json.dumps(issues))

    def test_current_report_requires_runtime_binding(self):
        state, rules, ctx = quality.load(self.base, self.task), quality.config(self.base, self.task), quality.context(self.base, self.task)
        with self.assertRaises(TypeError): quality.report(state, rules, ctx)
        with self.assertRaises(ValueError): quality.report(state, rules, ctx, base=None, task=self.task)

    def test_unavailable_source_revision_cannot_auto_accept_old_pass(self):
        self.reference_feature()
        self.checkpoint('q1-intake'); self.checkpoint('q2-plan')
        self.execute(); self.automatic_checkpoint(); self.decide(); self.checkpoint('q4-acceptance')
        with mock.patch.object(quality, 'git_revision', side_effect=OSError('unavailable')):
            current = self.view()
            self.assertFalse(current['checkpoints']['q3-draft']['reviewed'])
            self.assertFalse(current['checkpoints']['q4-acceptance']['reviewed'])
            before = quality.state_path(self.base, self.task).read_bytes()
            with self.assertRaisesRegex(ValueError, '源码版本核验不可用'):
                self.automatic_checkpoint()
            self.assertEqual(before, quality.state_path(self.base, self.task).read_bytes())

    def test_cross_repository_execution_requires_the_current_combination(self):
        self.reference_feature()
        base_context = quality.context(self.base, self.task)
        own = "tapdata/tapdata"
        dependency = "tapdata/tapdata-web"
        own_head = base_context["repositories"][own]["live_revision"]
        versions = {own: own_head, dependency: "b" * 40}
        original_context = quality.context
        def context(base, task):
            result = original_context(base, task)
            result["item_dependency_revisions"] = {"case-a": dict(versions)}
            return result
        with mock.patch.object(quality, "context", side_effect=context):
            self.checkpoint("q1-intake"); self.checkpoint("q2-plan")
            self.execute()
            with self.assertRaisesRegex(ValueError, "最后一次执行"):
                self.decide()
            self.execute(execution_id="combination", dependency_revisions=dict(versions))
            self.decide(evidence_id="combination")
            self.assertTrue(self.view()["items"]["case-a"]["decision_valid"])
            versions[dependency] = "c" * 40
            self.assertFalse(self.view()["items"]["case-a"]["decision_valid"])
            with self.assertRaisesRegex(ValueError, "最后一次执行"):
                self.decide(evidence_id="combination")

    def test_prepare_write_rescans_saved_body_with_current_sensitive_rules(self):
        self.apply('draft', {'id': 'summary', 'body': '待发送正文'})
        record = self.view()['publications']['summary']
        self.apply('confirm', {'id': 'summary', 'digest': record['digest'], 'proof': proof()})
        path = self.product / 'projects/tapdata/admission.json'
        admission = json.loads(path.read_text())
        admission['evidence_rules']['forbidden_patterns'].append({'pattern': '待发送正文', 'reason': '新增敏感规则'})
        path.write_text(json.dumps(admission))
        before = quality.state_path(self.base, self.task).read_bytes()
        with self.assertRaisesRegex(ValueError, '未生成发送意图'):
            self.apply('prepare_write', {'id': 'summary', 'digest': record['digest']})
        self.assertEqual(before, quality.state_path(self.base, self.task).read_bytes())

    def test_user_paths_and_credentials_remain_rejected(self):
        self.checkpoint('q1-intake', outcome='not_applicable')
        before = quality.state_path(self.base, self.task).read_bytes()
        for body in ('源码 /Users/fixture/source/owner/repo', '日志 /home/fixture/report.txt', 'password=fixture-secret'):
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, '敏感'):
                self.apply('draft', {'id': 'summary', 'body': body})
            self.assertEqual(before, quality.state_path(self.base, self.task).read_bytes())


    def test_literal_markdown_readback_preserves_backslashes_and_real_differences(self):
        from workflow.quality_write import body_matches
        original = '统计 [旧_新] *字面* P-01~P-11 L-02~L-06；路径 a\\b；正则 \\n'
        returned = '统计 \\[旧\\_新\\] \\*字面\\* P-01\\~P-11 L-02\\~L-06；路径 a\\b；正则 \\n'
        self.assertFalse(body_matches(original, returned))
        self.assertTrue(body_matches(original, returned, 'literal-markdown-v1'))
        for bad in (returned + 'extra', returned.replace('新', '变更'), returned.replace('a\\b', 'ab'),
                    returned.replace('\\n', '\n'), returned.replace('旧', '\\u65e7')):
            self.assertFalse(body_matches(original, bad, 'literal-markdown-v1'))
        self.apply('draft', {'id': 'literal', 'body': original})
        record = self.view()['publications']['literal']
        self.apply('confirm', {'id': 'literal', 'digest': record['digest'], 'proof': proof()})
        record = self.apply('prepare_write', {'id': 'literal', 'digest': record['digest']})['publications']['literal']
        self.apply('receipt', {'id': 'literal', 'operation_id': record['operation_id'], 'result': 'unknown'})
        payload = {'id': 'literal', 'operation_id': record['operation_id'], 'site': record['site'],
                   'issue_key': 'TAP-123', 'comment_id': '100', 'source_ref': 'fixture:jira/100',
                   'body': returned, 'body_representation': 'literal-markdown-v1'}
        with self.assertRaises(ValueError): self.apply('readback', dict(payload, issue_key='OTHER-1'))
        self.assertEqual('unknown', self.view()['publications']['literal']['status'])
        self.assertEqual('verified', self.apply('readback', payload)['publications']['literal']['status'])
        with self.assertRaises(ValueError): self.apply('prepare_write', {'id': 'literal', 'digest': record['digest']})

    def test_created_literal_range_readback_keeps_identity_and_original_intent(self):
        from workflow.quality_write import body_matches
        self.assertTrue(body_matches(r'原文 \~ 与 ~', r'原文 \\~ 与 \~', 'literal-markdown-v1'))
        self.assertFalse(body_matches(r'原文 \~', r'原文 ~', 'literal-markdown-v1'))
        self.assertFalse(body_matches('~', r'\\~', 'literal-markdown-v1'))
        self.apply('draft', {'id': 'range', 'body': '范围 P-01~P-11'})
        record = self.view()['publications']['range']
        self.apply('confirm', {'id': 'range', 'digest': record['digest'], 'proof': proof()})
        record = self.apply('prepare_write', {'id': 'range', 'digest': record['digest']})['publications']['range']
        self.apply('receipt', {'id': 'range', 'operation_id': record['operation_id'], 'result': 'created', 'comment_id': '101'})
        payload = {'id': 'range', 'operation_id': record['operation_id'], 'site': record['site'],
                   'issue_key': 'TAP-123', 'comment_id': '101', 'source_ref': 'fixture:jira/101',
                   'body': r'范围 P-01\~P-11', 'body_representation': 'literal-markdown-v1'}
        for changed in ({'comment_id': '102'}, {'operation_id': 'other'}, {'site': 'https://other.test'},
                        {'body': r'范围 P-01\~P-12'}, {'body_representation': 'exact-text'}):
            before = quality.state_path(self.base, self.task).read_bytes()
            with self.assertRaises(ValueError):
                self.apply('readback', dict(payload, **changed))
            self.assertEqual(before, quality.state_path(self.base, self.task).read_bytes())
        result = self.apply('readback', payload)['publications']['range']
        self.assertEqual('verified', result['status'])
        self.assertEqual(record['operation_id'], result['operation_id'])
        self.assertEqual('范围 P-01~P-11', result['body'])

    def test_literal_html_readback_reuses_created_intent_and_old_event_schema(self):
        from workflow import jira_literal_html
        original = 'TAP-123：首轮验证\n\n处置：P-01~P-11；路径 a\\b'
        expected_html = jira_literal_html.render(original)
        self.apply('draft', {'id': 'html', 'body': original})
        record = self.view()['publications']['html']
        self.apply('confirm', {'id': 'html', 'digest': record['digest'], 'proof': proof()})
        record = self.apply('prepare_write', {'id': 'html', 'digest': record['digest']})['publications']['html']
        self.apply('receipt', {'id': 'html', 'operation_id': record['operation_id'], 'result': 'created', 'comment_id': '102'})
        receipt = {'site': record['site'], 'issue_key': 'TAP-123', 'comment_id': '102',
                   'body': expected_html, 'source_ref': 'fixture:jira/102'}
        converted = jira_literal_html.compare(original, expected_html, receipt, record['site'], 'TAP-123', '102')
        self.assertEqual('created', self.view()['publications']['html']['status'])
        payload = {'id': 'html', 'operation_id': record['operation_id'], **converted}
        before = quality.state_path(self.base, self.task).read_bytes()
        with self.assertRaises(ValueError):
            self.apply('readback', dict(payload, operation_id='different'))
        self.assertEqual(before, quality.state_path(self.base, self.task).read_bytes())
        self.assertEqual('verified', self.apply('readback', payload)['publications']['html']['status'])
        saved = quality.load(self.base, self.task)
        self.assertEqual('exact-text', saved['events'][-1]['command']['payload']['body_representation'])
        publication = quality.replay(saved)['publications']['html']
        self.assertEqual(original, publication['body'])
        self.assertEqual(record['operation_id'], publication['operation_id'])
        with self.assertRaises(ValueError):
            self.apply('prepare_write', {'id': 'html', 'digest': record['digest']})

    def test_legacy_comment_events_replay_without_rewriting_body(self):
        profile = self.product / 'projects/tapdata/quality.json'
        current = profile.read_text(); rules = json.loads(current); rules['comment_format'] = 'human-text-v1'
        profile.write_text(json.dumps(rules))
        self.plan(); self.select(); self.checkpoint('q2-plan')
        body = self.view()['checkpoints']['q2-plan']['publication_body']
        self.apply('draft', {'id': 'legacy', 'checkpoint': 'q2-plan', 'body': body})
        record = self.view()['publications']['legacy']
        self.apply('confirm', {'id': 'legacy', 'digest': record['digest'], 'proof': proof()})
        record = self.apply('prepare_write', {'id': 'legacy', 'digest': record['digest']})['publications']['legacy']
        before = quality.state_path(self.base, self.task).read_bytes()
        profile.write_text(current)
        model = quality.replay(quality.load(self.base, self.task))
        self.assertEqual(body, model['publications']['legacy']['body'])
        self.assertEqual(before, quality.state_path(self.base, self.task).read_bytes())
        self.apply('readback', {'id': 'legacy', 'operation_id': record['operation_id'], 'site': record['site'],
            'issue_key': 'TAP-123', 'comment_id': '100', 'body': body, 'source_ref': 'fixture:legacy/100'})
        self.assertEqual('verified', self.view()['publications']['legacy']['status'])

    def test_literal_html_transport_preserves_content_required_by_publication_decision(self):
        self.checkpoint('q1-intake', outcome='not_applicable')
        original = '## TAP-123 验证结论\n\n结果：a_b & <检查>\n- SHA `abcdef`，待验证 P-01~P-11'
        self.apply('draft', {'id': 'native-html', 'body': original})
        draft = self.view()['publications']['native-html']
        self.apply('confirm', {'id': 'native-html', 'digest': draft['digest'], 'proof': proof()})
        prepare = {'id': 'native-html', 'digest': draft['digest'],
                   'comment_transport': {'format': 'literal-html-v1', 'author_account_id': 'fixture-actor'}}
        prepared = self.apply('prepare_write', prepare)
        record = prepared['publications']['native-html']
        marker = 'AgenticOps operation ' + record['operation_id']
        body = ('<h3>## TAP-123 验证结论</h3>'
                '<p><strong>结果：</strong>a_b &amp; &lt;检查&gt;<br>- SHA `abcdef`，待验证 P-01~P-11</p>'
                '<p>' + marker + '</p>')
        adf = {'type': 'doc', 'version': 1, 'content': [
            {'type': 'heading', 'attrs': {'level': 3}, 'content': [{'type': 'text', 'text': '## TAP-123 验证结论'}]},
            {'type': 'paragraph', 'content': [
                {'type': 'text', 'text': '结果：', 'marks': [{'type': 'strong'}]},
                {'type': 'text', 'text': 'a_b & <检查>'}, {'type': 'hardBreak'},
                {'type': 'text', 'text': '- SHA `abcdef`，待验证 P-01~P-11'}]},
            {'type': 'paragraph', 'content': [{'type': 'text', 'text': marker}]},
        ]}
        self.assertEqual({'site': record['site'], 'issue_key': 'TAP-123', 'body_format': 'html', 'body': body,
                          'rest_body': {'body': adf}}, quality.cli_report(prepared)['native_request'])
        self.assertEqual(original, record['body'])
        self.assertEqual(marker, self.view()['publications']['native-html']['delivery_marker'])
        self.assertNotIn('native_request', self.view())
        with self.assertRaises(ValueError):
            self.apply('prepare_write', prepare)

        operation = {'id': 'native-html', 'operation_id': record['operation_id']}
        self.apply('receipt', dict(operation, result='unknown'))
        observed = body.replace('<h3>', '<h3 data-local-id="fixture">').replace('<br>', '<br/>').replace('&amp;', '&#38;')
        payload = dict(operation, site=record['site'], issue_key='TAP-123', comment_id='104',
                       source_ref='fixture:jira/104', author_account_id='fixture-actor',
                       body_representation='literal-html-v1', body=observed)
        decision = {'checkpoint': 'q1-intake', 'snapshot': self.view()['checkpoints']['q1-intake']['publication_snapshot'],
                    'reason': '同轮发布', 'source_ref': 'fixture:jira/104', 'publication_id': 'native-html'}
        for change in ({'body': observed.replace('abcdef', 'fedcba')},
                       {'body': '<p>' + marker + '</p>'}, {'body': observed.replace(marker, '编号缺失')},
                       {'body': observed.replace('<strong>', '').replace('</strong>', '')},
                       {'body': original, 'body_representation': 'exact-text'},
                       {'author_account_id': 'another-actor'}, {'site': 'https://other.test'},
                       {'issue_key': 'OTHER-1'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.apply('readback', dict(payload, **change))
        with self.assertRaisesRegex(ValueError, '先回读原操作'):
            self.apply('publication_decision', decision)
        edited = copy.deepcopy(adf)
        edited['content'][1]['content'][-1]['text'] = '- SHA `fedcba`，待验证 P-01~P-11'
        rest_payload = dict(payload, body_representation='literal-adf-v1', body=adf)
        with self.assertRaisesRegex(ValueError, '正文'):
            self.apply('readback', dict(rest_payload, body=edited))
        with self.assertRaisesRegex(ValueError, '正文'):
            self.apply('readback', dict(rest_payload, body=observed))
        self.assertEqual('unknown', self.view()['publications']['native-html']['status'])
        self.assertEqual('verified', self.apply('readback', rest_payload)['publications']['native-html']['status'])
        self.assertTrue(self.apply('publication_decision', decision)['checkpoints']['q1-intake']['publication_resolved'])

    def test_notification_receipt_closes_delivery_and_content_uses_complete_response(self):
        from workflow import external_sync

        checkpoint = 'q1-intake'
        self.checkpoint(checkpoint, outcome='not_applicable')
        with self.assertRaisesRegex(ValueError, '检查点评论需要正文核验'):
            self.apply('draft', {'id': 'invalid', 'body': '检查点正文', 'checkpoint': checkpoint, 'delivery_only': True})

        def prepare(key, body, **draft_options):
            record = self.apply('draft', {'id': key, 'body': body, **draft_options})['publications'][key]
            binding = {'id': key, 'digest': record['digest']}
            self.apply('confirm', {**binding, 'proof': proof()})
            result = self.apply('prepare_write', {**binding, 'comment_transport': {
                'format': 'literal-html-v1', 'author_account_id': 'fixture-actor'}})
            return result, {'id': key, 'operation_id': result['publications'][key]['operation_id']}

        _, notice = prepare('notice', '已通知相关研发', delivery_only=True)
        receipt = dict(notice, result='created', comment_id='105')
        with self.assertRaisesRegex(ValueError, '回执来源'):
            self.apply('receipt', receipt)
        delivered = self.apply('receipt', dict(receipt, source_ref='fixture:jira/create/105'))
        self.assertEqual('delivered', delivered['publications']['notice']['status'])
        self.assertFalse(any(row['id'] == 'notice' for row in delivered['sync_actions']))
        self.assertFalse(any(row['kind'] == 'comment:notice'
                             for row in external_sync.existing_warnings(self.base, self.task)))
        decision = {'checkpoint': checkpoint, 'snapshot': self.view()['checkpoints'][checkpoint]['publication_snapshot'],
                    'reason': '测试合并发布', 'source_ref': 'fixture:jira/decision'}
        with self.assertRaisesRegex(ValueError, '远端回读'):
            self.apply('publication_decision', dict(decision, publication_id='notice'))

        lost, unknown = prepare('lost-notice', '另一条独立通知', delivery_only=True)
        self.apply('receipt', dict(unknown, result='unknown'))
        self.assertTrue(any(row['kind'] == 'comment:lost-notice' and row['status'] == 'unknown'
                            for row in external_sync.existing_warnings(self.base, self.task)))
        evidence, operation = prepare('evidence', '实际的验收正文')
        response = dict(operation, site=evidence['native_request']['site'], issue_key='TAP-123',
                        comment_id='106', author_account_id='fixture-actor', source_ref='fixture:jira/create/106',
                        body=evidence['native_request']['rest_body']['body'], body_representation='literal-adf-v1')
        with self.assertRaisesRegex(ValueError, '正文'):
            self.apply('readback', dict(response, body={}))
        verified = self.apply('readback', response)
        self.assertEqual('verified', verified['publications']['evidence']['status'])
        self.assertTrue(self.apply('publication_decision',
                                   dict(decision, publication_id='evidence'))['checkpoints'][checkpoint]['publication_resolved'])
        recovered = self.apply('readback', dict(response, **unknown, comment_id='107', source_ref='fixture:jira/107',
                                                body=lost['native_request']['rest_body']['body']))
        self.assertEqual('delivered', recovered['publications']['lost-notice']['status'])

    def test_publication_resolution_merges_without_claiming_unpublished_success(self):
        from workflow import external_sync
        self.plan(); self.select(); self.checkpoint('q1-intake'); self.checkpoint('q2-plan')
        cp = 'q1-intake'
        packet = self.view()['checkpoints'][cp]
        self.apply('publication_decision', {'checkpoint': cp, 'snapshot': packet['publication_snapshot'],
            'reason': '接管摘要已有相同信息，无新增结论', 'source_ref': 'fixture:takeover'})
        view = self.view()['checkpoints'][cp]
        self.assertTrue(view['publication_resolved']); self.assertFalse(view['published'])
        self.assertFalse(any(r.get('checkpoint') == cp for r in external_sync.actions(self.base, self.task)['sync_actions']))
        record = self.apply('draft', {'id': 'merged', 'body': '已确认修复错误传播；保留回退。'})['publications']['merged']
        self.apply('confirm', {'id': 'merged', 'digest': record['digest'], 'proof': proof()})
        record = self.apply('prepare_write', {'id': 'merged', 'digest': record['digest']})['publications']['merged']
        cp = 'q2-plan'; packet = self.view()['checkpoints'][cp]
        decision = {'checkpoint': cp, 'snapshot': packet['publication_snapshot'],
            'reason': '本轮方案集中反馈', 'source_ref': 'fixture:comment', 'publication_id': 'merged'}
        with self.assertRaisesRegex(ValueError, '先回读原操作'):
            self.apply('publication_decision', decision)
        self.apply('readback', {'id': 'merged', 'operation_id': record['operation_id'], 'site': record['site'],
            'issue_key': 'TAP-123', 'comment_id': 'merged-comment', 'body': record['body'], 'source_ref': 'fixture:comment'})
        self.apply('publication_decision', decision)
        self.assertTrue(self.view()['checkpoints'][cp]['publication_resolved'])
        self.task['facts']['fix_plan']['risks'].append('新增风险'); self.save_task()
        self.assertFalse(self.view()['checkpoints'][cp]['publication_resolved'])

    def test_collaboration_resolution_rechecks_changed_checkpoint_material(self):
        from workflow import quality_write

        self.taptest_plan()
        self.apply("jira_status", {"snapshot": self.taptest_snapshot()})
        checkpoint = "q4-acceptance"
        state = quality.load(self.base, self.task)
        ctx = dict(quality.context(self.base, self.task), execution_evidence_version=5)
        rules = quality.config(self.base, self.task)
        model = quality.replay(state, ctx)
        payload = {"checkpoint": checkpoint, "snapshot": quality_write.snapshot(model, rules, ctx, checkpoint),
                   "reason": "现有协作消息已覆盖当时的验收素材", "source_ref": "fixture:old-comment"}
        legacy = {"at": proof()["at"], "rules": rules, "context": ctx,
                  "command": {"action": "publication_decision", "payload": payload}}
        unchanged = "q1-intake"
        intact = dict(legacy, command={"action": "publication_decision", "payload": dict(payload,
            checkpoint=unchanged, snapshot=quality_write.snapshot(model, rules, ctx, unchanged))})
        state["events"].extend([intact, legacy])
        state["revision"] += 2
        task_store._write_json_atomic(quality.state_path(self.base, self.task), state)
        checkpoints = self.view()["checkpoints"]
        self.assertTrue(checkpoints[unchanged]["publication_resolved"])
        view = checkpoints[checkpoint]
        self.assertTrue(view["reviewed"])
        self.assertFalse(view["publication_resolved"])
        self.assertIn("fixture:TAP-T1", view["publication_body"])
        payload = dict(payload, snapshot=view["publication_snapshot"], reason="已核对当前 Jira 回读依据")
        updated = self.apply("publication_decision", payload)["checkpoints"][checkpoint]
        self.assertTrue(updated["publication_resolved"])
        self.assertEqual(legacy, quality.load(self.base, self.task)["events"][-2])

    def test_collaboration_draft_uses_original_versions_and_one_native_comment(self):
        from workflow import external_sync
        self.plan()
        self.select()
        with mock.patch("bootstrap.product_version.describe", return_value="main-v1.7-1-01234567"):
            self.checkpoint("q1-intake")
        with mock.patch("bootstrap.product_version.describe", return_value="main-v1.7-2-12345678"):
            self.checkpoint("q2-plan")

        def reviews():
            return [row for row in external_sync.actions(self.base, self.task)["sync_actions"]
                    if row["kind"] == "publication_review"]

        state = quality.load(self.base, self.task)
        original = copy.deepcopy(state)
        pending = reviews()
        self.assertEqual(pending, reviews())
        self.assertEqual(quality.load(self.base, self.task), original)
        combined = [r for r in pending if "draft_command" in r]
        self.assertEqual(1, len(combined), pending)
        command = combined[0]["draft_command"]
        body, key = command["payload"]["body"], command["payload"]["id"]
        self.assertLess(body.index("main-v1.7-1"), body.index("main-v1.7-2"))
        self.assertIn("复用已有用例 1 项", body)
        self.assertNotIn(self.task["run_id"], body)
        self.assertNotIn("agenticops_recording_version", self.view()["context"]["facts"])
        for event in state["events"]:
            event["context"]["facts"].pop("agenticops_recording_version", None)
        self.assertEqual(quality.replay(original), quality.replay(state))
        draft = self.apply("draft", command["payload"])["publications"][key]
        self.apply("confirm", {"id": key, "digest": draft["digest"], "proof": proof()})
        prepared = self.apply("prepare_write", {"id": key, "digest": draft["digest"],
            "comment_transport": {"format": "literal-html-v1", "author_account_id": "fixture-actor"}})
        operation = prepared["publications"][key]["operation_id"]
        html = prepared["native_request"]["body"]
        self.assertIn("main-v1.7-1", html)
        self.assertIn("复用已有用例 1 项", html)
        self.apply("receipt", {"id": key, "operation_id": operation, "result": "unknown"})
        self.assertFalse(any("draft_command" in row for row in reviews()))
        self.apply("readback", {"id": key, "operation_id": operation, "site": draft["site"],
            "issue_key": "TAP-123", "comment_id": "501", "author_account_id": "fixture-actor",
            "body_representation": "literal-html-v1", "body": html, "source_ref": "fixture:jira/501"})
        for row in pending:
            self.assertFalse(any("draft_command" in r for r in reviews()))
            self.apply("publication_decision", {"checkpoint": row["checkpoint"], "snapshot": row["snapshot"],
                "reason": "同轮统一发布", "source_ref": "fixture:jira/501", "publication_id": key})
        self.assertEqual([], reviews())

    def test_collaboration_draft_preserves_first_result_and_missing_original_version(self):
        from workflow import external_sync
        self.plan()
        self.select()
        self.execute(execution_id="initial", result="FAIL", kind="assertion")
        self.execute()
        with mock.patch("bootstrap.product_version.describe", side_effect=ValueError("unavailable")):
            self.automatic_checkpoint()
        rows = external_sync.actions(self.base, self.task)["sync_actions"]
        body = next(r["draft_command"]["payload"]["body"] for r in rows if "draft_command" in r)
        self.assertIn("AgenticOps 未知", body)
        self.assertIn("业务验收另行核对", body)
        self.assertIn("FAIL", body)
        self.assertLess(body.index("fixture:report/initial"), body.index("fixture:report/run-1"))

    def test_collaboration_keeps_mid_run_failure_and_distinguishes_repaired_revision(self):
        plan = self.plan()
        self.select()
        self.execute(execution_id="initial")
        self.execute(execution_id="failed", result="FAIL", kind="assertion")
        self.execute(execution_id="rerun")
        report = self.automatic_checkpoint()
        body = next(r["draft_command"]["payload"]["body"] for r in report["sync_actions"] if "draft_command" in r)
        self.assertLess(body.index("fixture:report/failed"), body.index("fixture:report/rerun"))

        self.apply("item", {"plan": dict(plan, target_revision="b" * 40), "reason": "已修改候选"})
        with self.assertRaisesRegex(ValueError, "首轮执行证据"):
            self.automatic_checkpoint()
        self.execute(execution_id="repaired")
        report = self.automatic_checkpoint()
        body = next(r["draft_command"]["payload"]["body"] for r in report["sync_actions"] if "draft_command" in r)
        old, current = body.split("首轮验证与 Draft PR")
        self.assertIn("a" * 40, old)
        self.assertIn("FAIL", old)
        self.assertIn("fixture:report/failed", old)
        self.assertNotIn("FAIL", current)
        self.assertNotIn("fixture:report/rerun", current)
        self.assertIn("b" * 40, current)
        self.assertIn("fixture:report/repaired", current)

    def test_collaboration_pause_preserves_failure_without_confirming_or_republishing_it(self):
        self.plan()
        self.select()
        report = self.execute(execution_id="failed", result="FAIL", kind="environment")
        row, = [r for r in report["sync_actions"] if "draft_command" in r]
        self.assertEqual([], row["included_checkpoints"])
        self.assertFalse(report["checkpoints"]["q3-draft"]["reviewed"])
        payload = row["draft_command"]["payload"]
        self.assertIn("FAIL（environment）", payload["body"])
        self.assertNotIn("PASS", payload["body"])
        key = payload["id"]
        draft = self.apply("draft", payload)["publications"][key]
        self.apply("confirm", {"id": key, "digest": draft["digest"], "proof": proof()})
        prepared = self.apply("prepare_write", {"id": key, "digest": draft["digest"]})
        operation = prepared["publications"][key]["operation_id"]
        waiting = self.apply("receipt", {"id": key, "operation_id": operation, "result": "unknown"})
        self.assertFalse(any("draft_command" in r for r in waiting["sync_actions"]))
        verified = self.apply("readback", {"id": key, "operation_id": operation, "site": draft["site"],
            "issue_key": "TAP-123", "comment_id": "502", "body": draft["body"], "source_ref": "fixture:jira/502"})
        self.assertFalse(any("draft_command" in r for r in verified["sync_actions"]))
        self.assertFalse(verified["checkpoints"]["q3-draft"]["reviewed"])
        self.execute()
        latest = self.automatic_checkpoint()
        body = next(r["draft_command"]["payload"]["body"] for r in latest["sync_actions"] if "draft_command" in r)
        self.assertNotIn("fixture:report/failed", body)
        self.assertIn("fixture:report/run-1", body)

    def test_stage_summary_omits_complex_plan_but_keeps_current_results_and_risks(self):
        from workflow.quality_write import jira_field_body
        self.feature_profile()
        plan = self.task['facts']['implementation_plan']
        plan['changes'] = [{'repository': 'owner/repo-' + str(i), 'steps': ['操作'] * 10} for i in range(20)]
        plan['risks'] = ['保留旧容错']; self.save_task()
        self.select(); self.checkpoint('q1-intake'); self.checkpoint('q2-plan')
        q2 = self.view()['checkpoints']['q2-plan']['publication_body']
        self.assertLess(len(q2), 1000); self.assertNotIn('repo-19', q2)
        self.assertIn('repo-19', jira_field_body(self.base, self.task, 'issue_analysis'))
        self.execute(); self.automatic_checkpoint(); self.decide(); self.checkpoint('q4-acceptance')
        q4 = self.view()['checkpoints']['q4-acceptance']['publication_body']
        self.assertIn('PASS', q4); self.assertNotIn('repo-19', q4)
        details = jira_field_body(self.base, self.task, 'fix_details')
        self.assertIn('验收处置：验收通过', details); self.assertIn('当前处置依据）：PASS', details)
        self.assertIn('fixture:report/run-1', details)
        self.assertNotIn('"executions":', details)


class FeatureFlowTests(unittest.TestCase):
    task_class = "feature_change"
    issue_type_id = "10010"
    issue_type_name = "故事"

    def setUp(self):
        version_read = mock.patch("bootstrap.product_version.describe", return_value="develop-v1.0-2-12345678")
        version_read.start(); self.addCleanup(version_read.stop)
        temp = tempfile.TemporaryDirectory(prefix="ao-feature-flow-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.ws, self.product = self.root / "station", self.root / "product"
        self.seed, self.remote = self.root / "seed", self.root / "remote.git"
        self.repo = "tapdata/tapdata"
        shutil.copytree(ROOT / "projects", self.product / "projects")
        shutil.copytree(ROOT / "contracts", self.product / "contracts")
        shutil.copytree(ROOT / "policies", self.product / "policies")
        # 此流程使用隔离的本地远端。中央 Wiki 刷新由共享仓专项验证。
        project_profile = self.product / "projects/tapdata/profile.json"
        profile = json.loads(project_profile.read_text())
        profile["wiki_update_before_takeover"] = False
        project_profile.write_text(json.dumps(profile))
        self.git("init", "-q", "-b", "develop", str(self.seed))
        (self.seed / "feature.py").write_text("def value():\n    return 0\n")
        (self.seed / "verify.py").write_text("from feature import value\nassert value() == 1\n")
        self.git("-C", str(self.seed), "add", ".")
        self.git("-C", str(self.seed), "commit", "-qm", "fixture base")
        self.git("clone", "-q", "--bare", str(self.seed), str(self.remote))
        catalog = self.product / "projects/tapdata/repositories.json"
        doc = json.loads(catalog.read_text())
        doc["repositories"][self.repo]["origin"] = str(self.remote)
        task_store._write_json_atomic(catalog, doc)
        task_store._write_json_atomic(self.ws / ".agenticops/station.json", {
            "schema_version": 4, "product_root": str(self.product), "source_pool": str(self.root / "pool"), "project": "tapdata",
            "station_id": "3" * 32, "agents": ["codex"],
            "branch_identity": {"schema_version": 1, "git_name": "Fixture", "source": "git_global_user_name"}})
        task_store.initialize_current(self.ws)
        initialize_station(self.ws)
        for name in ("source", "config", "runtime", "archive"):
            (self.ws / name).mkdir(exist_ok=True)
        profiles = self.product / "projects/tapdata/engineering-profiles.json"
        profile_doc = json.loads(profiles.read_text())
        profile_doc["profiles"]["full-application"]["repositories"] = [self.repo]
        profile_doc["profiles"]["full-application"]["optional_repositories"] = []
        profiles.write_text(json.dumps(profile_doc))

    def publish_summary(self):
        from workflow import test_coverage, verification
        current = self.read(); ctx = quality.context(self.ws, current)
        rules = quality.config(self.ws, current)
        model = quality.replay(quality.load(self.ws, current))
        material = model['verification'][self.repo]['ci']['data']
        packet = {'schema_version': 1, 'issue_key': 'TAP-123', 'run_id': current['run_id'],
                  'checks_exceptions': [], 'pull_requests': [{'repository': self.repo, 'number': 1,
                  'url': 'https://' + current['repositories'][0]['authorized_endpoint'].split('/', 1)[0] + '/' + self.repo + '/pull/1', 'headRefOid': material['head_revision'],
                  'state': 'OPEN', 'isDraft': True, 'source_ref': 'fixture:github', 'observed_at': self.proof()['at'],
                  'body': test_coverage.summary(verification.plan_rows(rules, ctx), material, 'develop-v1.0-2-12345678', model, rules['verification_plan']['case_coverage'])}]}
        path = task_store.interaction_path(self.ws, 'TAP-123', current['run_id'], 'pr-ready-input.json', create=True)
        path.write_text(json.dumps(packet))

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c",
            "user.email=fixture@example.test", *args], text=True).strip()

    def read(self):
        return task.load(self.ws, "TAP-123")

    def cli(self, tool, *args, expected=0, mutation=True):
        command = [sys.executable, str(product_cli(self.ws, "workflow/" + tool)), *args,
                   "--issue-key", "TAP-123", "--dir", str(self.ws)]
        if args[0] == "takeover":
            snapshot = self.root / "jira-type.json"
            from station_fixture import ownership_snapshot
            supplied = ownership_snapshot(self.ws)
            supplied['issue']['fields'].update(project={'key': 'TAP'}, issuetype={'id': self.issue_type_id, 'name': self.issue_type_name})
            if self.issue_type_id == '10008':
                supplied['issue']['fields']['status'] = {'id': '10029', 'name': '待办'}
            snapshot.write_text(json.dumps(supplied))
            command += ["--jira-input", str(snapshot)]
        if mutation and args[0] != "takeover":
            command += ["--expected-run-id", self.read()["run_id"]]
        if args[0] == "takeover" or args[:2] == ("repository", "add"):
            command += ["--operation-id", "op-fixture-" + str(task_store.read_current(self.ws)["revision"]),
                        "--expected-revision", str(task_store.read_current(self.ws)["revision"])]
        if args[0] == "advance":
            command += ["--expected-stage", self.read()["stage"]]
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        if args[0] == 'takeover' and expected == 0 and result.returncode == 0 and json.loads(result.stdout).get('status') != 'done':
            from station_fixture import complete_takeover_registration
            complete_takeover_registration(self.ws, supplied)
            result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result.stdout

    def view(self):
        state = self.read()
        return quality.report(quality.load(self.ws, state), quality.config(self.ws, state),
                              quality.context(self.ws, state), base=self.ws, task=state)

    def apply(self, action, payload):
        return quality.apply(self.ws, "TAP-123", self.read()["run_id"], self.view()["revision"],
                             {"action": action, "payload": payload})

    def proof(self):
        return {"actor": "fixture-reviewer", "source": "user_message", "reference": "fixture:decision",
                "at": datetime.now(timezone.utc).isoformat()}

    def checkpoint(self, name):
        view = self.view()["checkpoints"][name]
        if name == "q3-draft":
            return self.apply("auto_checkpoint", {"checkpoint": name, "digest": view["automatic_digest"],
                                                   "reason": "实际临时仓库测试已通过"})
        return self.apply("checkpoint", {"checkpoint": name, "digest": view["digest"],
            "decision": {"outcome": "accept", "reason": "夹具审查确认", "proof": self.proof()}})

    def execute(self, worktree, execution_id, expected):
        # 测试产物放到当前 run；避免 Python 缓存改变受控工作树指纹。
        result = subprocess.run([sys.executable, "-B", "verify.py"], cwd=worktree,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, expected)
        path = self.cli("task.py", "interaction-path", "--name", execution_id + ".log").strip()
        Path(path).write_text(result.stdout + result.stderr + "\nexit=" + str(result.returncode))
        self.cli("task.py", "record", "--key", "verification", "--value",
                 "python -B verify.py exit=" + str(result.returncode) + "; fixture:run/" + Path(path).name)
        plan = self.view()["items"]["behavior"]["plan"]
        self.apply("execute", {"item_id": "behavior", "execution": {
            **{k: plan[k] for k in ("case_ref", "case_version", "method", "repository", "target_revision")},
            "id": execution_id, "origin": "local_maven", "source_ref": "fixture:run/" + Path(path).name,
            "environment": "isolated-python-fixture", "observed_at": self.proof()["at"],
            "raw_result": "PASS" if result.returncode == 0 else "FAIL",
            "failure_kind": "none" if result.returncode == 0 else "assertion",
            "observation": "python -B verify.py exit=" + str(result.returncode)}})
        if result.returncode == 0:
            self.local_material = {"kind": "local", "repository": self.repo,
                "target_revision": plan["target_revision"], "source_ref": "fixture:run/" + Path(path).name,
                "analysis_ref": "fixture:confirmed-value-behavior", "case_review_ref": "fixture:verify.py-assertion",
                "case_version": "v1", "dependency_analysis_ref": "fixture:no-jar-dependency",
                "required_scope": ["feature.py:value"], "results": [{"scope": "feature.py:value", "level": "L1", "method": "integration", "result": "PASS",
                    "case_coverage": {"status": "covered", "reason": "verify.py 断言", "framework_supported": True, "cases": it_case_results()},
                    "report_ref": "fixture:run/" + Path(path).name, "tests": 1, "failures": 0, "errors": 0, "skipped": 0}]}
            self.apply("verification", self.local_material)

    def test_cli_intake_failure_recovery_upstream_merge_and_pr_ready(self):
        coordination_proof(self.ws, "TAP-123")
        self.cli("task.py", "takeover", "--task-class", self.task_class, "--version", "develop")
        run = self.read()["run_id"]
        self.cli("task.py", "takeover", "--task-class", self.task_class, "--version", "develop", expected=2)
        self.assertEqual(self.read()["run_id"], run)
        initial = Path(self.cli("task.py", "interaction-path", "--name", "jira-intake.json").strip())
        initial.write_text(json.dumps({"source_ref": "fixture:jira-intake", "issue": {
            "key": "TAP-123", "fields": {"issuetype": {"id": self.issue_type_id, "name": self.issue_type_name},
                "status": {"name": "Analyzed"}, "assignee": {"accountId": "fixture-reviewer"}}}}))
        self.cli("task.py", "snapshot", "--input", str(initial))
        self.cli("task.py", "advance", "--note", "fixture:已读 Analyzed 与负责人")
        self.cli("task.py", "advance", "--note", "缺项不能进入设计", expected=3)
        self.cli("task.py", "repository", "add", "--repo", self.repo,
                 "--base-branch", "develop", "--scope", "feature.py", "--verification", "python -B verify.py")
        repo = self.read()["repositories"][0]
        worktree = Path(repo["worktree"]["path"])
        frozen = repo["base_sha"]
        for key, value in {"acceptance_criteria": "value 返回 1", "target_repo": self.repo,
                           "verification_method": "python -B verify.py",
                           "scope_boundary": "feature.py"}.items():
            self.cli("task.py", "record", "--key", key, "--value", value)
        self.cli("task.py", "advance", "--note", "基线与输入已确认")
        plan_path = self.cli("task.py", "interaction-path", "--name", "implementation-plan.json").strip()
        implementation_plan = {"objective": "value 返回 1", "changes": ["修改返回值"],
            "acceptance": ["verify.py 断言返回值"], "risks": ["仅夹具"], "rollback": "回退 feature.py", **feature_review("value 返回 1", self.repo, "feature.py", "behavior")}
        implementation_plan['environment_readiness']['checks'][0].update(
            result='missing', required_for='verification', item_ids=['behavior'],
            detail='执行前由夹具准备并核验 Python 运行环境，不影响返回值修改')
        Path(plan_path).write_text(json.dumps(implementation_plan))
        self.cli("task.py", "record", "--key", "implementation_plan", "--input", plan_path)
        plan = {"id": "behavior", "checkpoint": "q3-draft", "timing": "after_fix",
                "case_ref": "verify.py", "case_version": "v1", "case_status": "existing", "method": "unit",
                "repository": self.repo, "target_revision": frozen, "criterion": "value 返回 1",
                "steps": "python -B verify.py", "expected_result": "PASS", "scope": "feature.py"}
        self.apply("item", {"plan": plan, "reason": "验收场景对应独立断言"})
        self.apply("select", {"item_id": "behavior", "digest": self.view()["items"]["behavior"]["plan_digest"],
                              "proof": self.proof()})
        self.cli("task.py", "advance", "--note", "未确认方案", expected=3)
        self.checkpoint("q1-intake"); self.checkpoint("q2-plan")
        self.cli("authorization.py", "grant", "--agent-id", "fixture", "--plan-version", "v1", expected=2)
        self.cli("task.py", "source-readiness")
        self.cli("authorization.py", "grant", "--agent-id", "fixture", "--plan-version", "v1")
        self.cli("task.py", "advance", "--note", "确认后开始开发")
        self.execute(worktree, "before", 1)
        failure = failures.apply(self.ws, "TAP-123", run, 0, {"action": "observe", "repository": self.repo,
            "check_id": "behavior", "label": "目标返回值断言失败", "attribution": "current_change",
            "evidence": "fixture:before-assertion"})
        problem = failure["problem_id"]
        failures.apply(self.ws, "TAP-123", run, 1, {"action": "start", "problem_id": problem, "stage": "local"})
        self.cli("task.py", "advance", "--note", "失败不能推进", expected=3)
        self.cli("task.py", "block", "--reason", "夹具断言失败，修复后重验")
        self.cli("task.py", "status", mutation=False)
        self.assertEqual(self.read()["run_id"], run)
        (worktree / "feature.py").write_text("def value():\n    return 1\n")
        self.git("-C", str(worktree), "add", "feature.py")
        self.git("-C", str(worktree), "commit", "-qm", "fixture implementation")
        before_merge = self.git("-C", str(worktree), "rev-parse", "HEAD")
        # 在本地裸仓制造真实上游变化，再按授权合并到任务分支，原冻结基线不变。
        (self.seed / "upstream.txt").write_text("upstream change\n")
        self.git("-C", str(self.seed), "add", "upstream.txt")
        self.git("-C", str(self.seed), "commit", "-qm", "fixture upstream")
        self.git("-C", str(self.seed), "push", "-q", str(self.remote), "develop")
        self.git("-C", str(worktree), "fetch", "-q", "origin", "develop")
        self.git("-C", str(worktree), "merge", "--no-edit", "origin/develop")
        head = self.git("-C", str(worktree), "rev-parse", "HEAD")
        self.assertNotEqual(head, frozen)
        self.assertEqual(self.read()["repositories"][0]["base_sha"], frozen)
        self.apply("item", {"plan": dict(plan, target_revision=head), "reason": "绑定合并后实际代码"})
        self.execute(worktree, "after", 0)
        with self.assertRaisesRegex(ValueError, "source_sync"):
            self.checkpoint("q3-draft")
        self.apply("verification", {"kind": "source_sync", "repository": self.repo, "target_revision": head,
            "source_ref": "fixture:bare-origin-fetch", "observed_at": self.proof()["at"], "source_branch": "develop",
            "source_revision": self.git("-C", str(worktree), "rev-parse", "origin/develop"),
            "before_merge_revision": before_merge, "impact_analysis_ref": "fixture:upstream-only-adds-text-file"})
        sync_state = quality.load(self.ws, self.read())
        saved_sync = sync_state['events'][-1]['command']
        self.assertEqual(2, saved_sync['payload']['binding_version'])
        self.assertTrue(saved_sync['payload']['sync']['contains_source'])
        with self.assertRaisesRegex(ValueError, '写入口'):
            self.apply('verification', saved_sync['payload'])
        self.assertEqual(sync_state, quality.load(self.ws, self.read()))
        with self.assertRaisesRegex(ValueError, "失败"):
            self.checkpoint("q3-draft")
        failures.apply(self.ws, "TAP-123", run, 2, {"action": "finish", "problem_id": problem,
            "result": "PASS", "source_revision": head, "evidence": self.local_material["source_ref"]})
        self.checkpoint("q3-draft")
        body = self.view()["checkpoints"]["q3-draft"]["publication_body"]
        self.assertIn("范围 feature.py:value", body)
        self.assertIn("用例/失败/错误/跳过 1/0/0/0", body)
        self.cli("task.py", "advance", "--note", "首轮验证完成")
        self.cli("task.py", "advance", "--note", "缺少人工验收", expected=3)
        self.cli("task.py", "repository", "record-result", "--repo", self.repo, "--pr", "1")
        args = SimpleNamespace(dir=self.ws, issue_key="TAP-123", expected_run_id=run,
                               repo=self.repo, pr="1", start_timeout=1, finish_timeout=1, interval=1)
        with mock.patch.object(ci, "fetch_rollup", return_value=([
                {"name": "fixture-check", "status": "COMPLETED", "conclusion": "SUCCESS"}], head)):
            self.assertEqual(ci.cmd_watch(args), 0)
        self.apply("verification", dict(self.local_material, kind="ci", run_ref="fixture:ci-run-1",
            checkout_ref="fixture:checkout-head", head_revision=head, attempt=1))
        self.checkpoint("q3-draft")
        self.apply("decide", {"item_id": "behavior", "digest": self.view()["items"]["behavior"]["digest"],
            "decision": {"outcome": "accept", "evidence_id": "after", "reason": "夹具人工验收",
                         "proof": self.proof()}})
        self.checkpoint("q4-acceptance")
        self.cli("task.py", "advance", "--note", "验收已确认")
        snapshot = Path(self.cli("task.py", "interaction-path", "--name", "jira-readback.json").strip())
        snapshot.write_text(json.dumps({"source_ref": "fixture:jira-readback", "issue": {
            "key": "TAP-123", "fields": {"issuetype": {"id": self.issue_type_id, "name": self.issue_type_name},
                "status": {"name": "Tests Passed"}, "issuelinks": []}}}))
        self.publish_summary()
        result = pr_ready.check(self.ws, "TAP-123", snapshot)
        self.assertTrue(result["preflight_ready"], result)
        self.assertEqual(self.task_class == "feature_change", bool(result["jira_status_todos"]))
        # 其它 Checks 全绿仍须真实集成测试，或研发对明确缺口作出决定。
        material = dict(copy.deepcopy(self.local_material), kind="ci", run_ref="fixture:ci-run-1",
                        checkout_ref="fixture:checkout-head", head_revision=head, attempt=1)
        material["results"][0]["method"] = "unit"
        self.apply("verification", material)
        self.assertFalse(pr_ready.check(self.ws, "TAP-123", snapshot)["preflight_ready"])
        material["results"][0].update(method="integration", result="UNKNOWN", report_ref="fixture:缺报告")
        material["results"][0]["case_coverage"]["cases"] = it_case_results("UNKNOWN")
        self.apply("verification", material)
        self.assertFalse(pr_ready.check(self.ws, "TAP-123", snapshot)["preflight_ready"])
        material["results"][0]["decision"] = {"reason": "报告未上传",
            "uncovered": "feature.py:value", "level": "L1", "follow_up": "研发安排补测；不替代已选用例验收", "proof": self.proof()}
        self.apply("verification", material)
        self.publish_summary()
        self.assertTrue(pr_ready.check(self.ws, "TAP-123", snapshot)["preflight_ready"])
        current = quality.replay(quality.load(self.ws, self.read()))
        self.assertEqual("UNKNOWN", current["verification"][self.repo]["ci"]["data"]["results"][0]["result"])
        # 明确缺口处置不能解除 PR Checks 条件。
        check_state = ci.load_state(self.ws, "TAP-123", "1", self.repo)
        check_state["history"].append({"head": head, "verdict": "skipped"})
        ci.save_state(self.ws, "TAP-123", "1", check_state)
        self.apply("verification", material)
        self.assertFalse(pr_ready.check(self.ws, "TAP-123", snapshot)["preflight_ready"])
        check_state = ci.load_state(self.ws, "TAP-123", "1", self.repo)
        check_state["history"].append({"head": head, "verdict": "success"})
        ci.save_state(self.ws, "TAP-123", "1", check_state)
        material["results"][0].update(result="PASS", report_ref="fixture:recovered-ci-report")
        material["results"][0]["case_coverage"]["cases"] = it_case_results("PASS")
        material["results"][0].pop("decision", None)
        self.apply("verification", material)
        # CI 重新观察使既有确认摘要失效，缺口决定不能替代重新验收。
        self.checkpoint("q3-draft")
        self.apply("decide", {"item_id": "behavior", "digest": self.view()["items"]["behavior"]["digest"],
            "decision": {"outcome": "accept", "evidence_id": "after", "reason": "夹具重新核对当前证据",
                         "proof": self.proof()}})
        self.checkpoint("q4-acceptance")
        before = task_store.task_path(self.ws, "TAP-123").read_bytes()
        self.publish_summary()
        self.assertTrue(pr_ready.check(self.ws, "TAP-123", snapshot)["preflight_ready"])
        self.assertEqual(task_store.task_path(self.ws, "TAP-123").read_bytes(), before)
        if self.task_class == "feature_change":
            from workflow import jira_status, station
            doc = json.loads(snapshot.read_text())
            ready_path = task_store.interaction_path(self.ws, "TAP-123", run, "pr-ready-input.json")
            packet = json.loads(ready_path.read_text())
            self.assertFalse(jira_status.delivery_ready(self.ws, self.read(), "pr_submitted", doc)[0])
            packet["pull_requests"][0]["isDraft"] = False
            ready_path.write_text(json.dumps(packet))
            self.assertTrue(jira_status.delivery_ready(self.ws, self.read(), "pr_submitted", doc)[0])
            doc["transitions"] = [{"id": "91", "to": {"name": "Pull Request Submitted"}, "fields": {}}]
            prepared = jira_status.prepare(self.ws, "TAP-123", "pr_submitted", doc, "op-fixture-submit")
            self.assertEqual("ready", prepared["outcome"], prepared)
            # 无关的早期字段不重复确认，当前表单仍完整回读。
            self.assertEqual([], prepared["blocking_fields"])
            doc["issue"]["fields"]["status"]["name"] = "Pull Request Submitted"
            jira_status.complete(self.ws, "TAP-123", "pr_submitted", "unknown", doc, "", "op-fixture-submit")
            self.assertFalse(jira_status.delivery_ready(self.ws, self.read(), "merged", doc)[0])
            self.apply("verification", {"kind": "review", "repository": self.repo, "target_revision": head,
                "source_ref": "fixture:all-review-pages", "complete": True, "items": []})
            self.checkpoint("q5-review"); self.checkpoint("q6-delivery")
            # 实际本地 Git 合并，外部 PR 快照仅模拟传输；不模拟通过完成门禁。
            self.git("-C", str(self.seed), "fetch", str(worktree), head)
            self.git("-C", str(self.seed), "merge", "--no-ff", "--no-edit", "FETCH_HEAD")
            merged = self.git("-C", str(self.seed), "rev-parse", "HEAD")
            delivery = {"repository": self.repo, "pr": "1", "target_branch": "develop",
                "candidate_head": head, "pr_head": head, "merged_at": self.proof()["at"],
                "merge_commit": merged, "readback_ref": "fixture:merged-pr"}
            delivery_path = Path(self.cli("task.py", "interaction-path", "--name", "delivery.json").strip())
            delivery_path.write_text(json.dumps(delivery))
            self.cli("task.py", "repository", "record-result", "--repo", self.repo, "--delivery-input", str(delivery_path))
            ready, problems = jira_status.delivery_ready(self.ws, self.read(), "merged", doc)
            self.assertTrue(ready, problems)
            next_result = json.loads(self.cli("task.py", "next", mutation=False))
            self.assertTrue(next_result['advance_ready'], next_result['blockers'])
            self.assertEqual("sync_jira_then_complete", next_result['delivery_handoff']['action'])
            self.assertIn(f"{self.repo} PR #1 已回读合入 develop。", next_result['progress']['summary'])
            self.assertTrue(any("Jira 结算尚无" in item for item in next_result['progress']['summary']))
            doc["transitions"] = [{"id": "111", "to": {"name": "Merged"}, "fields": {
                "customfield_10414": {"name": "Customer Requirement Acceptance", "required": False,
                                      "schema": {"type": "option"}}}}]
            missing_decision = jira_status.prepare(self.ws, "TAP-123", "merged", doc, "op-fixture-merged")
            self.assertEqual("decision_inputs_pending", missing_decision["reason"])
            self.assertIn("customfield_10414", missing_decision["blocking_fields"])
            # Jira 已到目标也不能替代当前候选合并核验。
            doc["issue"]["fields"]["status"]["name"] = "Merged"
            reached = jira_status.prepare(self.ws, "TAP-123", "merged", doc, "op-fixture-already-merged")
            self.assertEqual("satisfied", reached["outcome"])
            observed = json.loads(self.cli("task.py", "next", mutation=False))["progress"]["summary"]
            self.assertTrue(any("Jira 结算已回读为 Merged" in item for item in observed))
            self.cli("task.py", "repository", "record-result", "--repo", self.repo, "--pr", "2")
            bad = jira_status.prepare(self.ws, "TAP-123", "merged", doc, "op-fixture-newhead")
            self.assertEqual("delivery_not_verified", bad['reason'])
        (worktree / "feature.py").write_text("def value():\n    return 2\n")
        self.assertFalse(pr_ready.check(self.ws, "TAP-123", snapshot)["preflight_ready"])
        if self.task_class == "feature_change":
            self.git("-C", str(worktree), "checkout", "--", "feature.py")
            self.cli("task.py", "repository", "record-result", "--repo", self.repo, "--pr", "1")
            self.cli("task.py", "advance", "--note", "fixture:合并核验完成，Jira 审批缺项保留交接")
            final = json.loads(self.cli("task.py", "next", mutation=False))
            self.assertEqual("completed", final['stage'])
            self.assertEqual("cleanup_preflight", final['delivery_handoff']['action'])
            self.assertIn("仍须凭任务清理回执确认工位释放", final['progress']['summary'][0])
            self.assertNotIn("等待合并", final['guidance'])




class MixedRepositoryDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.rules = json.loads((ROOT / 'projects/tapdata/quality-feature.json').read_text())
        self.rules.pop('verification_plan')
        self.rules['pr_ready']['required_verification'] = []
        self.task = dict(issue_key='TAP-123', run_id='run', stage='ci_validation', repositories=[
            dict(repository='tapdata/connectors', pull_request='1', worktree={'final_revision': 'b' * 40}),
            dict(repository='tapdata/main', worktree={'final_revision': 'a' * 40})])
        self.ctx = {'repositories': {
            'tapdata/connectors': {'base_sha': 'a' * 40, 'live_revision': 'b' * 40},
            'tapdata/main': {'base_sha': 'a' * 40, 'live_revision': 'a' * 40}}}
        self.packet = {'checks_exceptions': [], 'pull_requests': [dict(repository='tapdata/connectors',
            number=1, url='https://github.com/tapdata/connectors/pull/1', headRefOid='b' * 40,
            state='OPEN', isDraft=False, source_ref='fixture:github', observed_at=proof()['at'])]}
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for owner, name, value in [
            (task_store, 'read_task', self.task), (quality, 'config', self.rules),
            (quality, 'context', self.ctx), (quality, 'load', {}), (quality, 'replay', {}),
            (pr_ready, 'submission_input', self.packet), (pr_ready, 'quality_problems', []),
            (pr_ready, 'linked_test_confirmation_problems', []),
            (pr_ready.jira_tests, 'acceptance_tests', ([], [], [])),
            (pr_ready.jira_status, 'load_state', {'attempts': {}}),
            (pr_ready.jira_status, 'config', {'attempts': {}}),
            (ci, 'current_states', [dict(repository='tapdata/connectors', pr='1',
                history=[dict(head='b' * 40, verdict='success')])])]:
            self.stack.enter_context(mock.patch.object(owner, name, return_value=value))
        from workflow import external_sync
        self.stack.enter_context(mock.patch.object(external_sync, 'warnings', return_value=[]))

    def check(self):
        return pr_ready.check_snapshot('unused', 'TAP-123', {'source_ref': 'fixture:jira'})

    def test_mixed_feature_requires_only_changed_repository_delivery(self):
        result = self.check()
        self.assertTrue(result['ready'], result)
        self.assertEqual(['tapdata/connectors'], [r['repository'] for r in result['pull_requests']])
        self.packet['pull_requests'][0]['isDraft'] = True
        self.assertFalse(self.check()['ready'])

    def test_merged_repository_does_not_require_open_readback(self):
        name = "tapdata/connectors"
        self.task["task_repositories"] = {name: {"repository_id": name, "target_branch": "develop",
            "observation": {"results": {"pull_request": "1"}}, "deliveries": [
                {"repository": name, "pr": "1", "target_branch": "develop", "candidate_head": "b" * 40,
                 "pr_head": "b" * 40, "merge_commit": "c" * 40, "readback_ref": "fixture:merged",
                 "merged_at": proof()["at"]}]}}
        self.packet["pull_requests"][0]["state"] = "MERGED"
        result = self.check()
        self.assertTrue(result["ready"], result)
        self.assertEqual([], result["pull_requests"])
        self.assertEqual(["1"], [row["pr"] for row in result["merged_deliveries"]])
        self.task["task_repositories"][name]["observation"]["follow_up_after_pr"] = "1"
        self.assertFalse(self.check()["ready"])

    def test_dirty_unknown_new_commit_or_missing_baseline_requires_delivery(self):
        state = self.ctx['repositories']['tapdata/main']
        for revision in ('b' * 40, 'a' * 40 + ':worktree:dirty', 'unavailable', None):
            with self.subTest(revision=revision):
                state['live_revision'] = revision
                result = self.check()
                self.assertFalse(result['ready'])
                self.assertTrue(any('tapdata/main' in p for p in result['checks']['pr_checks']['problems']))
        state['live_revision'] = 'a' * 40
        del state['base_sha']
        self.assertFalse(self.check()['ready'])

    def test_entirely_unchanged_feature_is_not_general_task(self):
        self.ctx['repositories']['tapdata/connectors']['live_revision'] = 'a' * 40
        self.assertFalse(self.check()['preflight_ready'])
        self.assertTrue(self.check()['pr_required'])
        self.rules['allow_no_source_change_plan'] = True
        self.assertTrue(self.check()['ready'])
        self.assertFalse(self.check()['pr_required'])

    def test_local_review_source_sync_and_unresolved_failures_remain(self):
        from workflow import verification
        ctx = {'repositories': {'tapdata/main': self.ctx['repositories']['tapdata/main']}}
        result = verification.problems({}, ctx, ['local', 'review', 'source_sync', 'ci'], self.rules)
        self.assertEqual(['tapdata/main 缺少 local 验证材料', 'tapdata/main 缺少 review 验证材料',
                          'tapdata/main 缺少 source_sync 验证材料'], result)
        ctx['failures'] = {'failure': {'status': 'unresolved', 'attempts': 1}}
        self.assertTrue(any('失败 failure' in p for p in verification.problems({}, ctx, ['ci'], self.rules)))


class NoSourceChangePlanTests(unittest.TestCase):
    def setUp(self):
        self.rules = json.loads((ROOT / 'projects/tapdata/quality-feature.json').read_text())
        self.rules.update(json.loads((ROOT / 'projects/tapdata/quality-general.json').read_text()))
        self.plan = dict(objective='核验已有成果', changes=[], acceptance=['报告有可回查证据'],
                         risks=['证据缺失'], rollback='保留原成果')
        self.plan.update(feature_review('报告有可回查证据', 'tapdata/tapdata', '验收报告', 'case-a'))
        self.plan['scope_rationale']['changes'] = []
        self.plan['integration_tests'][0].update(level='N/A', cases=[], rationale='不修改业务代码')
        self.ctx = {'facts': {'implementation_plan': self.plan, 'acceptance_criteria': '报告有可回查证据'},
                    'repositories': {'tapdata/tapdata': {'base_sha': 'a' * 40, 'live_revision': 'a' * 40}}}
        self.model = {'items': {'case-a': {'plan': {'timing': 'after_fix', 'repository': 'tapdata/tapdata'}}}}

    def problems(self):
        return quality.plan_problems(self.model, self.rules, self.ctx)

    def test_explicit_empty_plan_preserves_acceptance_and_other_requirements(self):
        self.assertEqual([], self.problems())
        self.plan['acceptance_mapping'][0]['case_ids'] = []
        self.assertIn('AC 映射缺少用例引用', self.problems())
        self.plan['rollback'] = ''
        self.assertTrue(any('rollback' in p for p in self.problems()))

    def test_missing_or_changed_sources_cannot_use_empty_plan(self):
        for revision in ('b' * 40, 'unavailable', 'worktree:dirty', None):
            with self.subTest(revision=revision):
                self.ctx['repositories']['tapdata/tapdata']['live_revision'] = revision
                self.assertTrue(any('changes' in p for p in self.problems()))
        self.ctx['repositories'] = {}
        self.assertTrue(any('changes' in p for p in self.problems()))

    def test_multirepo_partial_change_and_missing_baseline(self):
        self.ctx['repositories']['other/repo'] = {'base_sha': 'a' * 40, 'live_revision': 'b' * 40}
        self.assertTrue(any('changes' in p for p in self.problems()))
        del self.ctx['repositories']['other/repo']
        del self.ctx['repositories']['tapdata/tapdata']['base_sha']
        self.assertTrue(any('changes' in p for p in self.problems()))

    def test_feature_contract_and_nonempty_or_missing_intent_not_relaxed(self):
        self.rules.pop('allow_no_source_change_plan')
        self.assertTrue(any('changes' in p for p in self.problems()))
        self.rules['allow_no_source_change_plan'] = True
        for value in (None, '', {}, ['将修改业务代码']):
            with self.subTest(value=value):
                self.plan['changes'] = value
                self.assertTrue(any('scope_rationale.changes' in p for p in self.problems()))

    def test_material_checks_still_require_local_validation_and_review(self):
        from workflow import verification
        problems = verification.problems({}, self.ctx, ['local', 'review', 'ci', 'source_sync'], self.rules)
        self.assertEqual(['tapdata/tapdata 缺少 local 验证材料', 'tapdata/tapdata 缺少 review 验证材料'], problems)


class GeneralFlowTests(FeatureFlowTests):
    task_class = "general_task"
    issue_type_id = "10008"
    issue_type_name = "任务"


class TestCoverageClosureTests(unittest.TestCase):
    def setUp(self):
        from workflow import verification, test_coverage
        self.v, self.c = verification, test_coverage
        self.rules = json.loads((ROOT / 'projects/tapdata/quality.json').read_text())
        self.repo, self.head = 'tapdata/tapdata', 'a' * 40
        self.row = {'repository': self.repo, 'scope': '模块:行为', 'level': 'L1', 'framework_supported': True, 'framework_ref': 'fixture:framework-source', 'knowledge_ref': 'fixture:wiki',
                    'rationale': '跨模块边界', 'cases': it_plan_cases(), 'case_strategy': '复用正常用例，新增异常场景', 'execution_plan': 'CI'}
        self.ctx = {'repositories': {self.repo: {'live_revision': self.head, 'ci_digest': 'ci-1'}},
                    'facts': {'fix_plan': {'integration_tests': [self.row]}}, 'failures': {}}
        self.result = {'scope': self.row['scope'], 'level': 'L1', 'method': 'integration', 'result': 'PASS',
                       'report_ref': 'fixture:report', 'tests': 2, 'failures': 0, 'errors': 0, 'skipped': 0,
                       'case_coverage': {'status': 'covered', 'reason': '正常与异常用例完整',
                                         'framework_supported': True, 'cases': it_case_results()}}
        self.material = {'kind': 'ci', 'repository': self.repo, 'target_revision': self.head, 'head_revision': self.head,
                         'source_ref': 'fixture:ci', 'analysis_ref': 'fixture:analysis', 'case_review_ref': 'fixture:cases',
                         'case_version': 'v1', 'dependency_analysis_ref': 'fixture:no-deps', 'run_ref': 'fixture:run',
                         'checkout_ref': 'fixture:checkout', 'attempt': 1,
                         'required_scope': [self.row['scope']], 'results': [self.result]}
        self.task = {'repositories': [{'repository': self.repo, 'pull_request': '9'}]}
        self.url = 'https://github.com/' + self.repo + '/pull/9'
        self.packet = {'pull_requests': [{'repository': self.repo, 'number': 9, 'url': self.url,
                        'headRefOid': self.head, 'state': 'OPEN', 'isDraft': True,
                        'source_ref': 'fixture:github', 'observed_at': proof()['at']}], 'issues': []}
        self.rules['verification_plan']['case_coverage'] = {'issue_min_level': 1, 'issue_when_unsupported': True}
        self.config = self.rules['verification_plan']['case_coverage']
        self.version = 'develop-v1.0-2-12345678'
        self.refresh()

    def refresh(self):
        self.model = {}; self.v.record(self.model, self.material, self.ctx, self.rules)
        self.packet['pull_requests'][0]['body'] = self.c.summary([self.row], self.material, self.version)

    def problems(self):
        return (self.v.problems(self.model, self.ctx, ['ci'], self.rules)
                + self.c.publication_problems(self.task, self.packet, self.model, self.ctx, self.rules, self.version)[0])

    def missing(self, level='L1', supported=True):
        self.row['level'] = level
        self.result['level'] = level
        self.result['result'] = 'NOT_RUN'
        self.result['decision'] = {'reason': '用例尚未完成', 'uncovered': self.row['scope'], 'level': level,
                                   'follow_up': '完成后执行', 'proof': proof()}
        self.result['case_coverage'] = {'status': 'missing', 'reason': '尚未编写异常用例', 'framework_supported': supported,
            'cases': [{'id': 'behavior', 'status': 'missing', 'result': 'NOT_RUN', 'report_ref': 'fixture:pending'}],
            'decision': {'reason': '本次延期补齐异常场景', 'uncovered': self.row['scope'], 'level': level,
                         'follow_up': '研发跟进补测', 'proof': proof()}}

    def link_issue(self, repository='tapdata/test-framework'):
        url = 'https://github.com/' + repository + '/issues/23'
        self.result['case_coverage']['issue'] = {'repository': repository, 'url': url}
        self.packet['issues'] = [{'repository': repository, 'url': url, 'body': '关联 PR：' + self.url,
                                 'source_ref': 'fixture:issue-readback', 'observed_at': proof()['at']}]
        self.refresh()

    def test_compact_summary_keeps_case_mapping_and_tail_without_ci_repetition(self):
        body = self.packet['pull_requests'][0]['body']
        self.assertIn('模块:行为 / L1 / behavior', body)
        self.assertIn('复用', body)
        self.assertIn('fixture:verify.py', body)
        self.assertIn('已有断言覆盖目标行为', body)
        self.assertNotIn(self.result['report_ref'], body)
        self.assertNotIn('PASS', body)
        self.assertGreater(body.count('\n'), 5)
        self.assertEqual(1, body.count('AgenticOps 版本 '))
        content, _, footer = body.rpartition('\n\n---\n\n')
        self.packet['pull_requests'][0]['body'] = '## 变更说明\n\n人工说明保留。\n\n' + content + '\n\n## 风险与依赖\n\n依赖另仓发布。\n\n---\n\n关联任务：TAP-123\n\n' + footer
        self.assertEqual([], self.problems())
        self.packet['pull_requests'][0]['body'] = footer + '\n\n' + content
        self.assertTrue(self.problems())

    def test_legacy_current_summary_keeps_admission_but_not_stale_evidence(self):
        self.packet['pull_requests'][0]['body'] = self.c.legacy_summary([self.row], self.material, self.version)
        self.assertEqual([], self.problems())
        self.version = 'main-v1.0-3-changed'
        self.assertTrue(self.problems())
        self.assertEqual(self.head, self.material['head_revision'])

    def test_only_ready_pr_can_reuse_a_verified_historical_version_with_current_summary(self):
        prior = self.version
        row = self.packet['pull_requests'][0]
        self.version = 'develop-v1.0-3-87654321'
        def problems():
            return self.c.publication_problems(self.task, self.packet, self.model, self.ctx, self.rules,
                                               self.version, historical_version=lambda stamp: stamp == prior)[0]
        row['isDraft'] = True
        self.assertTrue(problems())
        row['isDraft'] = False
        self.assertEqual([], problems())
        body = row['body']
        row['body'] = body.replace(prior, 'unknown-v1.0-2-abcdef01')
        self.assertTrue(problems())
        row['body'] = body.replace(self.head, 'e' * 40)
        self.assertTrue(problems())
        row['body'] = self.c.legacy_summary([self.row], self.material, prior)
        self.assertEqual([], problems())
        row['isDraft'] = True
        self.assertTrue(problems())

    def test_pr_summary_does_not_render_ci_bound_to_withdrawn_repository(self):
        optional = 'tapdata/tapdata-manager'
        self.ctx['repositories'][optional] = {'live_revision': 'b' * 40}
        self.refresh()
        self.ctx['repositories'].pop(optional)
        self.ctx['withdrawn_repositories'] = [optional]
        problems, summaries = self.c.publication_problems(
            self.task, self.packet, self.model, self.ctx, self.rules, self.version)
        self.assertTrue(any('ci 材料已失效' in reason for reason in problems), problems)
        self.assertNotIn(self.repo, summaries)
        self.refresh()
        problems, summaries = self.c.publication_problems(
            self.task, self.packet, self.model, self.ctx, self.rules, self.version)
        self.assertEqual([], problems)
        self.assertIn('已覆盖', summaries[self.repo])

    def test_summary_retains_nonexecution_and_missing_case_dispositions(self):
        self.missing(); self.link_issue()
        body = self.packet['pull_requests'][0]['body']
        self.assertIn('应写未写', body)
        self.assertIn('用例尚未完成', body)
        self.assertIn('NOT\\_RUN', body)
        self.assertIn('研发跟进补测', body)
        self.assertIn('fixture:confirmation-1', body)
        self.assertEqual([], self.problems())

    def test_existing_coverage_needs_no_issue_and_draft_can_pass_preflight(self):
        self.assertEqual([], self.problems())
        self.assertEqual([], self.packet['issues'])
        self.assertIn('AgenticOps 版本 ' + self.version, self.packet['pull_requests'][0]['body'])

    def test_l1_missing_even_with_partial_pass_requires_decision_and_issue(self):
        self.missing(); self.refresh()
        self.assertTrue(any('Issue' in p for p in self.problems()))
        self.link_issue(); self.assertEqual([], self.problems())
        del self.result['case_coverage']['decision']; self.refresh()
        self.assertTrue(any('人工决定' in p for p in self.problems()))
        self.assertEqual('NOT_RUN', self.material['results'][0]['result'])

    def test_threshold_multi_level_and_unsupported_are_one_rule(self):
        for level, supported, required in [('L0', True, False), ('L0', False, True), ('L1', True, True),
                                            ('L2', True, True), ('L3', True, True)]:
            self.missing(level, supported); self.packet['issues'] = []; self.refresh()
            self.assertEqual(required, bool(self.problems()), (level, supported))
            if required:
                self.link_issue(); self.assertEqual([], self.problems())
        self.config['issue_min_level'] = 2
        self.missing('L1'); self.refresh(); self.assertEqual([], self.problems())

    def test_written_but_not_run_preserves_execution_gap_without_issue(self):
        self.result['result'] = 'NOT_RUN'; self.result['case_coverage']['cases'] = it_case_results('NOT_RUN'); self.refresh(); self.assertTrue(self.problems())
        self.result['decision'] = {'reason': '环境暂不可用', 'uncovered': self.row['scope'], 'level': 'L1',
                                  'follow_up': '恢复环境后运行', 'proof': proof()}
        self.refresh(); self.assertEqual([], self.problems())
        self.assertIn('NOT\\_RUN', self.packet['pull_requests'][0]['body'])
        self.assertEqual([], self.packet['issues'])

    def test_cross_repository_bidirectional_readback_and_repeat_are_required(self):
        self.missing(); self.link_issue(); original = copy.deepcopy(self.packet)
        for _ in range(2): self.assertEqual([], self.problems())
        self.assertEqual(original, self.packet)
        for field, value in [('body', '尚未回链'), ('repository', 'wrong/repo'), ('observed_at', ''), ('source_ref', '')]:
            self.packet = copy.deepcopy(original); self.packet['issues'][0][field] = value
            self.assertTrue(self.problems(), field)
        self.packet = copy.deepcopy(original); self.packet['issues'].append(copy.deepcopy(self.packet['issues'][0]))
        self.assertTrue(self.problems())
        self.packet = copy.deepcopy(original); self.packet['issues'][0]['body'] = self.url + '0'
        self.assertTrue(self.problems())

    def test_issue_link_with_underscore_and_shared_issue_snapshot(self):
        self.missing(); self.link_issue('tapdata/test_framework')
        self.assertEqual([], self.problems())
        row = dict(self.row, scope='模块:第二场景')
        result = copy.deepcopy(self.result); result['scope'] = row['scope']
        result['case_coverage']['decision']['uncovered'] = row['scope']
        result['decision']['uncovered'] = row['scope']
        self.ctx['facts']['fix_plan']['integration_tests'].append(row)
        self.material['required_scope'].append(row['scope']); self.material['results'].append(result)
        self.model = {}; self.v.record(self.model, self.material, self.ctx, self.rules)
        self.packet['pull_requests'][0]['body'] = self.c.summary([self.row, row], self.material, self.version)
        self.assertEqual([], self.problems()); self.assertEqual(1, len(self.packet['issues']))

    def test_current_head_body_version_and_visible_summary(self):
        original = copy.deepcopy(self.packet)
        for field, value in [('headRefOid', 'b' * 40), ('url', self.url + '0'), ('state', 'CLOSED'), ('observed_at', '')]:
            self.packet = copy.deepcopy(original); self.packet['pull_requests'][0][field] = value
            self.assertTrue(self.problems(), field)
        for template in ('<!-- %s -->', '```markdown\n%s\n```', '~~~\n%s\n~~~'):
            self.packet = copy.deepcopy(original)
            self.packet['pull_requests'][0]['body'] = template % original['pull_requests'][0]['body']
            self.assertTrue(self.problems())
        self.packet = copy.deepcopy(original)
        self.version = 'develop-v1.0-3-87654321'; self.assertTrue(self.problems())

    def test_plan_head_or_ci_change_invalidates_materials(self):
        self.missing(); self.link_issue(); self.assertEqual([], self.problems())
        for field in ('live_revision', 'ci_digest'):
            old = self.ctx['repositories'][self.repo][field]
            self.ctx['repositories'][self.repo][field] = 'changed'; self.assertTrue(self.problems())
            self.ctx['repositories'][self.repo][field] = old
        self.row['rationale'] = '新判断'; self.assertTrue(self.problems())

    def test_invalid_levels_and_incomplete_coverage_fail_closed(self):
        for level in ('unknown', 'L-1', 'L1 and L2', ''):
            self.row['level'] = level; self.refresh(); self.assertTrue(self.problems())
        self.row['level'] = 'L1'
        for case in (None, {}, {'status': 'covered'}, {'status': 'not_applicable', 'reason': '不适用', 'framework_supported': True}):
            self.result['case_coverage'] = case
            self.model = {}; self.v.record(self.model, self.material, self.ctx, self.rules)
            self.assertTrue(self.problems())

    def test_legacy_events_keep_their_rules_and_no_false_compatibility(self):
        old = copy.deepcopy(self.rules); del old['verification_plan']['case_coverage']
        self.result.pop('case_coverage')
        state = {'events': [{'command': {'action': 'verification', 'payload': self.material},
                           'rules': old, 'context': self.ctx}]}
        before = copy.deepcopy(state); model = quality.replay(state)
        self.assertEqual([], self.v.problems(model, self.ctx, ['ci'], old))
        self.assertTrue(self.v.problems(model, self.ctx, ['ci'], self.rules))
        self.assertEqual(before, state)

    def test_same_scope_multiple_levels_are_independently_accepted(self):
        low_row = copy.deepcopy(self.row)
        low_result = copy.deepcopy(self.result)
        self.missing('L2'); self.link_issue()
        self.ctx['facts']['fix_plan']['integration_tests'].insert(0, low_row)
        self.material['results'].insert(0, low_result)
        self.refresh()
        self.packet['pull_requests'][0]['body'] = self.c.summary([low_row, self.row], self.material, self.version)
        self.assertEqual([], self.problems())
        body = self.packet['pull_requests'][0]['body']
        self.assertIn('模块:行为 / L1', body)
        self.assertIn('模块:行为 / L2', body)
        self.assertIn('尚未完成', body)
        self.assertEqual('PASS', low_result['result'])
        self.assertEqual('NOT_RUN', self.result['result'])
        self.result['case_coverage']['decision']['level'] = 'L1'
        self.refresh()
        self.assertTrue(any('当前场景及级别' in p for p in self.problems()))
        self.result['case_coverage']['decision']['level'] = 'L2'
        self.result['decision']['level'] = 'L1'
        self.refresh()
        self.assertTrue(any('当前场景及级别' in p for p in self.problems()))
        self.material['results'].pop()
        self.refresh()
        self.assertTrue(any('精确覆盖' in p for p in self.problems()))

    def test_duplicate_and_combined_levels_fail_closed(self):
        self.ctx['facts']['fix_plan']['integration_tests'].append(copy.deepcopy(self.row))
        self.assertTrue(any('重复' in p for p in self.v.plan_problems(self.rules, self.ctx)))
        self.ctx['facts']['fix_plan']['integration_tests'].pop()
        self.material['results'].append(copy.deepcopy(self.result))
        with self.assertRaisesRegex(ValueError, '重复'):
            self.refresh()
        self.material['results'].pop()
        for value in ('L1,L2', 'L01', 'L1 L2', None):
            self.row['level'] = value
            self.assertTrue(self.v.plan_problems(self.rules, self.ctx))
            self.result['level'] = value
            with self.assertRaises(ValueError): self.refresh()

    def test_mixed_reuse_modify_new_require_individual_evidence(self):
        for change in ('modify', 'new'):
            self.row['cases'].append({'id': change, 'change': change, 'reason': '覆盖新增边界',
                                      'baseline_ref': 'fixture:original@sha'})
            self.result['case_coverage']['cases'].append({'id': change, 'status': 'written',
                'case_ref': 'fixture:' + change + '@current', 'change_ref': 'fixture:diff-' + change,
                'result': 'PASS', 'report_ref': 'fixture:report-' + change})
        self.result['tests'] = 3
        self.refresh(); self.assertEqual([], self.problems())
        for label in ('复用', '修改', '新增'):
            self.assertIn(label, self.packet['pull_requests'][0]['body'])
        actual = self.result['case_coverage']['cases']
        for field in ('change_ref', 'case_ref', 'report_ref'):
            old = actual[1].pop(field); self.refresh(); self.assertTrue(self.problems(), field)
            actual[1][field] = old
        baseline = self.row['cases'][1].pop('baseline_ref')
        self.assertTrue(self.v.plan_problems(self.rules, self.ctx))
        self.row['cases'][1]['baseline_ref'] = baseline
        original = copy.deepcopy(actual)
        for cases in (original[:-1], original + [original[0]], original + [dict(original[0], id='extra')]):
            self.result['case_coverage']['cases'] = cases
            self.refresh(); self.assertTrue(self.problems())
        self.result['case_coverage']['cases'] = original
        original[-1].update(status='missing', result='NOT_RUN')
        self.refresh(); self.assertTrue(self.problems())
        original[-1].update(status='written', result='SKIPPED')
        self.refresh(); self.assertTrue(self.problems())
        original[-1]['result'] = 'PASS'
        self.result['tests'] = 2
        self.refresh(); self.assertTrue(self.problems())

    def test_unwritten_new_case_cannot_claim_coverage_or_pass(self):
        self.row['cases'][0].update(change='new', reason='新行为')
        self.missing(); self.link_issue(); self.assertEqual([], self.problems())
        self.result['case_coverage']['status'] = 'covered'
        self.refresh(); self.assertTrue(self.problems())
        self.result['case_coverage']['status'] = 'missing'
        self.result['result'] = 'PASS'
        self.refresh(); self.assertTrue(self.problems())

    def test_case_plan_changes_invalidate_prior_material(self):
        self.row['cases'][0]['change'] = 'modify'
        self.assertTrue(any('方案' in p for p in self.problems()))

    def test_not_applicable_has_no_cases_and_cannot_pass(self):
        self.row.update(level='N/A', cases=[])
        self.result.update(level='N/A', result='NOT_RUN', decision={
            'reason': '行为不适用 IT', 'uncovered': self.row['scope'], 'level': 'N/A',
            'follow_up': '保留其它验证', 'proof': proof()})
        self.result['case_coverage'] = {'status': 'not_applicable', 'reason': '行为无适用 IT',
                                      'framework_supported': True, 'cases': []}
        self.refresh(); self.assertEqual([], self.problems())
        self.result['result'] = 'PASS'; self.refresh(); self.assertTrue(self.problems())

class VerificationContractTests(unittest.TestCase):
    def setUp(self):
        from workflow import verification
        self.v = verification
        self.ctx = {"repositories": {"a/repo": {"live_revision": "a" * 40, "ci_digest": "run-1"}}, "failures": {}}
        self.p = {"kind": "local", "repository": "a/repo", "target_revision": "a" * 40,
            "source_ref": "fixture:report", "analysis_ref": "fixture:diff", "case_review_ref": "fixture:assertion",
            "case_version": "case-v1", "dependency_analysis_ref": "fixture:no-jars",
            "required_scope": ["module:behavior"], "results": [{"scope": "module:behavior", "result": "PASS",
                "report_ref": "fixture:report", "tests": 1, "failures": 0, "errors": 0, "skipped": 0}]}

    def integration_rules(self):
        rules = json.loads((ROOT / "projects/tapdata/quality.json").read_text())
        self.ctx["facts"] = {"fix_plan": {"integration_tests": [{"repository": "a/repo",
            "scope": "module:behavior", "level": "L1", "framework_supported": True, "framework_ref": "fixture:framework-source", "knowledge_ref": "fixture:wiki",
            "rationale": "模块对外行为", "cases": it_plan_cases(), "case_strategy": "复用正常路径，新增边界",
            "execution_plan": "本地与 CI 模块全量，回读真实报告"}]}}
        return rules

    def ci_material(self):
        p = dict(copy.deepcopy(self.p), kind="ci", head_revision="a" * 40,
                 run_ref="fixture:run", checkout_ref="fixture:checkout", attempt=1)
        p["results"][0]["method"] = "integration"
        p["results"][0]["level"] = "L1"
        p["results"][0]["case_coverage"] = {"status": "covered", "reason": "真实用例覆盖", "framework_supported": True, "cases": it_case_results()}
        return p

    def test_checkpoint_publication_omits_stale_ci_on_unchanged_repository(self):
        from workflow import quality_write
        rules = json.loads((ROOT / "projects/tapdata/quality-feature.json").read_text())
        rules.pop("verification_plan")
        checkpoints = ("q5-review", "q6-delivery")
        rules["verification_checkpoints"] = {cp: ["ci"] for cp in checkpoints}
        ctx = dict(self.ctx, issue_key="TAP-123", run_id="TAP-123-00000001",
                   facts={key: "已核实" for key in rules["plan_fact_keys"]})
        repos = ctx["repositories"]
        repos["a/repo"]["base_sha"] = "a" * 40
        repos["b/repo"] = {"live_revision": "b" * 40, "base_sha": "a" * 40, "ci_digest": "run-2"}
        repos["c/optional"] = {"live_revision": "c" * 40, "base_sha": "c" * 40}
        model = {"items": {}, "checkpoints": {}, "publications": {}}
        stale = self.ci_material()
        stale["results"][0]["report_ref"] = "fixture:stale-ci-pass"
        self.v.record(model, stale, ctx, rules)
        del repos["c/optional"]
        current = self.ci_material()
        current.update(repository="b/repo", target_revision="b" * 40, head_revision="b" * 40)
        current["results"][0]["report_ref"] = "fixture:current-ci-pass"
        self.v.record(model, current, ctx, rules)
        self.assertTrue(self.v.material_problems(model["verification"]["a/repo"]["ci"], "a/repo", "ci", ctx, rules))
        self.assertEqual([], self.v.problems(model, ctx, ["ci"], rules))
        for cp in checkpoints:
            for style in ("human-text-v1", "human-text-v2", "human-text-v3"):
                with self.subTest(checkpoint=cp, style=style):
                    rules["comment_format"] = style
                    digest = quality.checkpoint_view(model, cp, rules, ctx)["digest"]
                    model["checkpoints"][cp] = {"digest": digest, "decision": {"outcome": "not_applicable", "reason": "验证材料范围核对"}}
                    body = quality_write.checkpoint_body(model, cp, rules, ctx)
                    self.assertIn("fixture:current-ci-pass", body)
                    self.assertNotIn("fixture:stale-ci-pass", body)
                    historical = quality_write.checkpoint_body(model, cp, rules, dict(ctx, execution_evidence_version=2))
                    self.assertIn("fixture:stale-ci-pass", historical)

    def test_ci_cannot_omit_planned_integration_even_when_other_checks_pass(self):
        rules = self.integration_rules()
        for mutation in ("method", "scope"):
            p = self.ci_material()
            if mutation == "method":
                p["results"][0]["method"] = "unit"
            else:
                p["required_scope"] = ["lint"]
                p["results"][0]["scope"] = "lint"
            model = {}; self.v.record(model, p, self.ctx, rules)
            errors = self.v.problems(model, self.ctx, ["ci"], rules)
            self.assertTrue(any("请求研发确认" in error for error in errors), errors)
        # 本地验证不被 CI 计划额外扩大，继续沿用既有合同。
        model = {}; self.v.record(model, self.p, self.ctx, rules)
        self.assertEqual([], self.v.problems(model, self.ctx, ["local"], rules))

    def test_each_ci_gap_needs_explicit_scope_decision_and_keeps_raw_result(self):
        rules = self.integration_rules()
        for raw, reason in (("NOT_RUN", "其它 Checks 成功但未执行集成测试"),
                            ("NOT_RUN", "工作流未触发"), ("SKIPPED", "跳过"),
                            ("UNKNOWN", "零用例"), ("UNKNOWN", "缺报告"), ("FAIL", "断言失败")):
            p = self.ci_material()
            p["results"][0].update(result=raw, report_ref="fixture:" + reason)
            p["results"][0]["case_coverage"]["cases"] = it_case_results(raw)
            if reason == "工作流未触发":
                p["run_status"] = "not_triggered"
                for key in ("run_ref", "attempt", "checkout_ref"): p.pop(key)
            model = {}; self.v.record(model, p, self.ctx, rules)
            self.assertTrue(self.v.problems(model, self.ctx, ["ci"], rules))
            decision = {"reason": reason, "uncovered": "module:behavior",
                        "level": "L1", "follow_up": "由研发安排补测；仅确认本次验证缺口", "proof": proof()}
            p["results"][0]["decision"] = decision
            model = {}; self.v.record(model, p, self.ctx, rules)
            if raw == "FAIL":
                self.assertTrue(self.v.problems(model, self.ctx, ["ci"], rules))
            else:
                self.assertEqual([], self.v.problems(model, self.ctx, ["ci"], rules))
            self.assertEqual(raw, model["verification"]["a/repo"]["ci"]["data"]["results"][0]["result"])
            p["results"][0]["decision"]["proof"]["source"] = "jira_issue"
            with self.assertRaises(ValueError): self.v.record({}, p, self.ctx, rules)

    def test_not_triggered_ci_rejects_fabricated_run_or_pass(self):
        self.integration_rules()
        p = self.ci_material(); p["run_status"] = "not_triggered"
        for key in ("run_ref", "attempt", "checkout_ref"): p.pop(key)
        p["results"][0]["result"] = "NOT_RUN"
        for key, value in (("run_ref", "fake"), ("attempt", 1), ("checkout_ref", "fake"), ("run_status", "unknown")):
            with self.assertRaises(ValueError): self.v.record({}, dict(p, **{key: value}), self.ctx)
        p["results"][0]["result"] = "PASS"
        with self.assertRaises(ValueError): self.v.record({}, p, self.ctx)

    def test_plan_and_head_changes_invalidate_ci_gap_decisions(self):
        rules = self.integration_rules(); p = self.ci_material()
        model = {}; self.v.record(model, p, self.ctx, rules)
        self.assertEqual([], self.v.problems(model, self.ctx, ["ci"], rules))
        for field in ("scope", "level", "knowledge_ref", "execution_plan"):
            ctx = copy.deepcopy(self.ctx)
            ctx["facts"]["fix_plan"]["integration_tests"][0][field] = "changed"
            self.assertTrue(self.v.problems(model, ctx, ["ci"], rules))
        for field in ("live_revision", "ci_digest"):
            ctx = copy.deepcopy(self.ctx); ctx["repositories"]["a/repo"][field] = "changed"
            self.assertTrue(self.v.problems(model, ctx, ["ci"], rules))

    def test_old_verification_events_replay_without_inventing_new_coverage(self):
        rules = self.integration_rules(); p = self.ci_material(); p["results"][0].pop("method")
        old = copy.deepcopy(rules); old.pop("verification_plan")
        state = {"events": [{"command": {"action": "verification", "payload": p},
                             "rules": old, "context": copy.deepcopy(self.ctx)}]}
        original = copy.deepcopy(state); model = quality.replay(state)
        self.assertNotIn("plan_digest", model["verification"]["a/repo"]["ci"])
        self.assertEqual([], self.v.problems(model, self.ctx, ["ci"], old))
        self.assertTrue(self.v.problems(model, self.ctx, ["ci"], rules))
        self.assertEqual(original, state)
        self.assertEqual(model, quality.replay(state))

    def source_material(self, version=True):
        row = self.ctx['repositories']['a/repo']
        row.update(repository='a/repo', base_branch='develop', work_branch='task', base_sha='a' * 40,
                   catalog_digest='catalog', approved_scope='module', verification_method='unit')
        self.ctx['repositories']['b/tests'] = {'live_revision': 'b' * 40}
        payload = {'kind': 'source_sync', 'repository': 'a/repo', 'target_revision': 'a' * 40,
                   'source_ref': 'fixture:fetch', 'source_branch': 'develop', 'source_revision': 'a' * 40,
                   'observed_at': proof()['at'], 'impact_analysis_ref': 'fixture:impact',
                   'sync': {'task_revision': 'a' * 40, 'base_revision': 'a' * 40,
                            'work_branch': 'task', 'contains_source': True}}
        if version:
            payload['binding_version'] = 2
        return payload

    def source_problems(self, model, ctx):
        return [p for p in self.v.problems(model, ctx, ['source_sync']) if p.startswith('a/repo')]

    def test_source_binding_is_local_but_legacy_replay_remains_global(self):
        for version in (False, True):
            p = self.source_material(version)
            state = {'events': [{'command': {'action': 'verification', 'payload': p},
                                 'rules': {}, 'context': copy.deepcopy(self.ctx)}]}
            original = copy.deepcopy(state)
            model = quality.replay(state)
            self.assertEqual([], self.source_problems(model, self.ctx))
            changed = copy.deepcopy(self.ctx)
            changed['repositories']['b/tests']['live_revision'] = 'c' * 40
            changed['repositories']['b/tests']['approved_scope'] = 'expanded'
            self.assertEqual(not version, bool(self.source_problems(model, changed)))
            self.assertTrue(any('b/tests 缺少' in p for p in self.v.problems(model, changed, ['source_sync'])))
            self.assertEqual(original, state)
            self.assertEqual(model, quality.replay(state))

    def test_source_own_binding_changes_and_failures_still_block(self):
        p = self.source_material()
        model = {}; self.v.record(model, p, self.ctx)
        for key in ('live_revision', 'repository', 'base_branch', 'work_branch', 'base_sha',
                    'catalog_digest', 'approved_scope', 'verification_method'):
            changed = copy.deepcopy(self.ctx)
            changed['repositories']['a/repo'][key] = 'changed'
            with self.subTest(key=key):
                self.assertTrue(self.source_problems(model, changed))
        changed = copy.deepcopy(self.ctx)
        changed['failures']['pending'] = {'status': 'running', 'attempts': 1}
        self.assertTrue(any('失败' in p for p in self.v.problems(model, changed, ['source_sync'])))
        for key, value in (('source_branch', 'other'), ('target_revision', 'c' * 40)):
            with self.assertRaises(ValueError):
                self.v.record({}, dict(p, **{key: value}), self.ctx)

    def test_binding_version_cannot_be_supplied_or_reinterpreted(self):
        p = self.source_material()
        with self.assertRaisesRegex(ValueError, '写入口'):
            quality.validate_command({'action': 'verification', 'payload': p})
        for version in (1, 3, '2', True, None):
            with self.subTest(version=version), self.assertRaises(ValueError):
                self.v.record({}, dict(p, binding_version=version), self.ctx)
        for kind in ('local', 'ci', 'review'):
            with self.assertRaisesRegex(ValueError, '绑定版本'):
                self.v.record({}, dict(p, kind=kind), self.ctx)
        model = {}; self.v.record(model, p, self.ctx)
        model['verification']['a/repo']['source_sync']['data']['binding_version'] = 99
        with self.assertRaises(ValueError):
            self.v.problems(model, self.ctx, ['source_sync'])

    def test_missing_scopes_missing_reports_and_false_pass_rejected(self):
        for change in ({"results": []}, {"required_scope": ["module:behavior", "upper:consumer"]}):
            with self.assertRaises(ValueError):
                self.v.record({}, dict(self.p, **change), self.ctx)
        for change in ({"tests": 0}, {"skipped": 1}, {"failures": 1}, {"report_ref": ""}):
            p = copy.deepcopy(self.p); p["results"][0].update(change)
            with self.assertRaises(ValueError):
                self.v.record({}, p, self.ctx)

    def test_current_versions_and_ci_observation_bind_records(self):
        model = {}
        self.v.record(model, self.p, self.ctx)
        self.assertEqual([], self.v.problems(model, self.ctx, ["local"]))
        self.assertTrue(self.v.problems(model, self.ctx, ["ci"]))
        ci_p = dict(self.p, kind="ci", head_revision="a" * 40, run_ref="fixture:run", checkout_ref="fixture:checkout", attempt=1)
        self.v.record(model, ci_p, self.ctx)
        self.ctx["repositories"]["a/repo"]["ci_digest"] = "rerun-2"
        self.assertTrue(self.v.problems(model, self.ctx, ["ci"]))
        self.assertEqual([], self.v.problems(model, self.ctx, ["local"]))
        self.ctx["repositories"]["upper/repo"] = {"live_revision": "b" * 40}
        self.assertTrue(self.v.problems(model, self.ctx, ["local"]))
        with self.assertRaises(ValueError):
            self.v.record({}, dict(ci_p, head_revision="b" * 40), self.ctx)

    def test_accepting_gap_keeps_unknown_and_requires_exact_scope(self):
        p = copy.deepcopy(self.p); p["results"][0]["result"] = "UNKNOWN"
        model = {}; self.v.record(model, p, self.ctx)
        self.assertTrue(self.v.problems(model, self.ctx, ["local"]))
        decision = {"reason": "框架不支持", "uncovered": "other", "follow_up": "关联任务处理", "proof": proof()}
        p["results"][0]["decision"] = decision
        with self.assertRaises(ValueError):
            self.v.record({}, p, self.ctx)
        decision["uncovered"] = "module:behavior"
        self.v.record(model, p, self.ctx)
        self.assertEqual([], self.v.problems(model, self.ctx, ["local"]))
        self.assertEqual("UNKNOWN", model["verification"]["a/repo"]["local"]["data"]["results"][0]["result"])

    def test_scope_change_invalidates_same_sha_material_and_keeps_history(self):
        for field in ("approved_scope", "verification_method", "catalog_digest", "base_branch", "work_branch"):
            with self.subTest(field=field):
                ctx = copy.deepcopy(self.ctx)
                model = {}
                self.v.record(model, self.p, ctx)
                saved = copy.deepcopy(model)
                ctx["repositories"]["a/repo"][field] = "changed"
                self.assertTrue(self.v.problems(model, ctx, ["local"]))
                self.assertEqual(saved, model)
                # 历史日志按事件时 context 重放，无需迁移状态或更改 epoch。
                replayed = {}
                self.v.record(replayed, self.p, self.ctx)
                self.assertEqual(saved, replayed)

    def test_pending_review_and_unresolved_failure_block(self):
        p = {"kind": "review", "repository": "a/repo", "target_revision": "a" * 40,
             "source_ref": "fixture:all-pages", "complete": True,
             "items": [{"id": "thread-1", "source_ref": "fixture:thread", "reason": "待修复", "status": "pending"}]}
        model = {}; self.v.record(model, p, self.ctx)
        self.assertTrue(self.v.problems(model, self.ctx, ["review"]))
        p["items"][0].update(status="fixed", verification_ref="fixture:retest")
        self.v.record(model, p, self.ctx)
        self.assertEqual([], self.v.problems(model, self.ctx, ["review"]))
        self.ctx["failures"]["problem"] = {"status": "running", "attempts": 1}
        self.assertTrue(self.v.problems(model, self.ctx, ["review"]))

    def test_changed_jar_invalidates_without_breaking_history_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            jar = Path(directory).resolve() / "library.jar"
            jar.write_bytes(b"version-one")
            digest = self.v.file_hash(jar)
            p = dict(self.p, jars=[{"built_path": str(jar), "consumed_path": str(jar),
                "built_sha256": digest, "consumed_sha256": digest, "loaded_from": "fixture:classpath"}])
            model = {}; self.v.record(model, p, self.ctx); self.v.verify_artifacts(p)
            self.assertEqual([], self.v.problems(model, self.ctx, ["local"]))
            jar.write_bytes(b"version-two")
            # 重放历史不读当下文件，仍可读取旧结果并提交重新验证。
            self.v.record({}, p, self.ctx)
            self.assertTrue(self.v.problems(model, self.ctx, ["local"]))
            with self.assertRaises(ValueError):
                self.v.verify_artifacts(p)


class SyncRecoveryTests(unittest.TestCase):
    setUp = QualityTests.setUp
    save_task = QualityTests.save_task
    view = QualityTests.view
    apply = QualityTests.apply
    publication = QualityTests.publication
    select = QualityTests.select
    checkpoint = QualityTests.checkpoint
    plan = QualityTests.plan

    def test_cleanup_audits_existing_and_previous_run_without_live_report(self):
        from workflow import external_sync, station_resources
        self.publication()
        with mock.patch.object(quality, 'report', side_effect=AssertionError('禁止当前报告')), \
                mock.patch.object(quality, 'context', side_effect=AssertionError('禁止当前上下文')):
            with self.assertRaisesRegex(ValueError, '外部写入'):
                station_resources.verify_known_external(self.base, self.task)
            self.task['run_id'] = 'run-abcdefabcdef'
            self.task['task_class'] = 'technical_task'
            self.save_task()
            pending = external_sync.existing_warnings(self.base, self.task)
            self.assertTrue(any(r['status'] == 'unknown' and r['run_id'] == 'run-0123456789ab' for r in pending))
            with self.assertRaisesRegex(ValueError, '外部写入'):
                station_resources.verify_known_external(self.base, self.task)
        path = quality.state_path(self.base, dict(self.task, run_id='run-0123456789ab'))
        state = json.loads(path.read_text()); state['revision'] += 1
        path.write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError, 'revision'):
            station_resources.verify_known_external(self.base, self.task)

    def test_cleanup_deferred_comment_is_not_an_unknown_write(self):
        from workflow import station_resources
        record = self.publication()
        self.apply('receipt', {'id': 'summary', 'operation_id': record['operation_id'],
            'result': 'deferred', 'reason': '明确未发送'})
        with mock.patch.object(quality, 'report', side_effect=AssertionError('禁止当前报告')):
            station_resources.verify_known_external(self.base, self.task)

    def terminal(self):
        self.task.update(stage="completed", outcome="completed")
        self.save_task()

    def readback(self, record):
        return self.apply("readback", {"id": "summary", "operation_id": record["operation_id"],
            "site": record["site"], "issue_key": "TAP-123", "comment_id": "123",
            "body": record["body"], "source_ref": "fixture:jira/comment/123"})

    def test_completed_sync_display_preserves_receipt_without_new_sync_guidance(self):
        from workflow import external_sync
        record = self.publication()
        self.task['facts']['fix_plan'] = '已有方案'
        self.terminal()
        before = task_state_snapshot(self.base)
        view = external_sync.actions(self.base, self.task)
        self.assertIsNone(view['takeover']['next_step'])
        self.assertEqual('historical', view['takeover']['status'])
        action = next(row for row in view['sync_actions'] if row['id'] == 'summary')
        self.assertEqual('readback', action['next_action'])
        self.assertEqual(record['operation_id'], action['record']['operation_id'])
        self.assertEqual(record['body'], action['record']['body'])
        fields = [row for row in view['sync_actions'] if row['kind'] == 'jira_field']
        self.assertTrue(fields)
        self.assertTrue(all(row['next_action'] == 'manual_handoff' for row in fields))
        text = json.dumps(view, ensure_ascii=False)
        for misleading in ('接管待收尾', '合并人工内容后同步', '按已有授权补写', '下次阶段同步'):
            self.assertNotIn(misleading, text)
        self.assertEqual(before, task_state_snapshot(self.base))
        self.assertEqual('verified', self.readback(record)['publications']['summary']['status'])

    def test_completed_sync_failure_does_not_restart_takeover(self):
        from workflow import external_sync
        self.terminal()
        with mock.patch.object(external_sync, 'actions', side_effect=ValueError('损坏')):
            view = external_sync.safe_actions(self.base, self.task)
        self.assertEqual('historical', view['takeover']['status'])
        self.assertNotIn('接管待收尾', view['takeover']['label'])
        self.assertEqual([], view['sync_actions'])
        self.assertTrue(view['sync_diagnostics'])

    def test_completed_receipt_only_preserves_task_and_authorization(self):
        record = self.publication()
        self.terminal()
        before = task_state_snapshot(self.base)
        with self.assertRaisesRegex(ValueError, "终止"):
            self.apply("draft", {"id": "another", "body": "不得发送"})
        done = self.readback(record)
        self.assertEqual(done["publications"]["summary"]["status"], "verified")
        self.assertEqual(before, task_state_snapshot(self.base))
        self.assertFalse(task_store.authorization_path(self.base, "TAP-123").exists())
        with self.assertRaises(ValueError):
            self.readback(record)

    def test_archive_and_confirmed_exit_reject_without_writing(self):
        from workflow import station_operation
        record = self.publication()
        self.terminal()
        original = quality.state_path(self.base, self.task).read_bytes()
        for extra in ({"archive_payload": {}}, {"archive_record": {}}, {"archive_evidence": "{}"},
                      {"steps": {"archive-publish:0": {"before": {}, "expected": {}, "receipt": None}}},
                      {"request": {"confirmed_digest": "a" * 64}}, {"cleanup_plan": {}},
                      {"plan_revisions": []}, {"handoff": {}}):
            operation = {"kind": "archive", "status": "running", "phase": "intent", "run_id": self.task["run_id"], "request": {}, **extra}
            with self.subTest(extra=extra), mock.patch.object(station_operation, "read", return_value=operation):
                with self.assertRaises(ValueError):
                    self.readback(record)
                self.assertEqual(original, quality.state_path(self.base, self.task).read_bytes())

    def test_empty_takeover_reservation_allows_original_comment_readback(self):
        from workflow import archive_store
        target = archive_store.reserve(self.base, self.task['issue_key'], self.task['run_id'])
        record = self.publication()
        before = task_state_snapshot(self.base)
        self.assertEqual('verified', self.readback(record)['publications']['summary']['status'])
        self.assertEqual(before, task_state_snapshot(self.base))
        self.assertEqual([], list(target.iterdir()))

    def test_terminal_archive_content_or_unsafe_target_rejects_comment_readback(self):
        from workflow import archive_store
        target = archive_store.reserve(self.base, self.task['issue_key'], self.task['run_id'])
        record = self.publication()
        self.terminal()
        before = quality.state_path(self.base, self.task).read_bytes()
        for name in ('record.json', 'result-fixture.json', 'unknown'):
            with self.subTest(name=name):
                item = target / name
                item.write_text('{}')
                with self.assertRaisesRegex(ValueError, '归档证据已冻结'):
                    self.readback(record)
                self.assertEqual(before, quality.state_path(self.base, self.task).read_bytes())
                item.unlink()
        target.rmdir()
        destination = self.base / 'external-archive'
        destination.mkdir()
        target.symlink_to(destination, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, '归档证据已冻结'):
            self.readback(record)
        target.unlink()
        target.write_text('invalid archive target')
        with self.assertRaisesRegex(ValueError, '归档证据已冻结'):
            self.readback(record)
        self.assertEqual(before, quality.state_path(self.base, self.task).read_bytes())

    def archive_request(self, task):
        from workflow import external_sync
        return {'handoff': {'plan': '已确认方案', 'progress': '已有实施进展',
            'remaining': '继续核实任务成果', 'environment': '新工位重新准备',
            'discard_repositories': {name: 'fixture:explicit-discard' for name in task.get('task_repositories', {})},
            'unresolved_operations': {row['kind']: 'fixture:original-publication-readback'
                                      for row in external_sync.existing_warnings(self.base, task)}}}

    def archive_receipt(self, operation):
        result = operation['archive_result']
        return {**{key: result[key] for key in ('site', 'issue_key', 'body')},
                'comment_id': 'archive-123', 'source_ref': 'fixture:jira/archive-123'}

    def test_completed_archive_keeps_active_receipts_and_next_work_available(self):
        from workflow import station, station_operation, archive_store
        record = self.publication()
        task = task_store.read_task(self.base)
        request = self.archive_request(task)
        pending = station.execute(self.base, 'archive', task['issue_key'], task['run_id'],
                                  task['_revision'], 'op-active-archive', request)
        operation = station.execute(self.base, 'archive', task['issue_key'], task['run_id'],
                                    task['_revision'], 'op-active-archive', request,
                                    jira_readback=self.archive_receipt(pending))
        self.assertEqual('done', operation['status'])
        directory = archive_store.run_directory(self.base, task['run_id'])
        before = {p.name: p.read_bytes() for p in directory.iterdir()}
        current_before = task_state_snapshot(self.base)
        self.assertEqual('verified', self.readback(record)['publications']['summary']['status'])
        self.apply('draft', {'id': 'next', 'body': '归档后继续处理'})
        self.assertEqual(current_before, task_state_snapshot(self.base))
        self.assertEqual(before, {p.name: p.read_bytes() for p in directory.iterdir()})
        # 后续完成操作替换归档操作记录，也不能重新冻结历史快照所属任务。
        digest = self.view()['publications']['next']['digest']
        self.apply('confirm', {'id': 'next', 'digest': digest, 'proof': proof()})
        next_record = self.apply('prepare_write', {'id': 'next', 'digest': digest})['publications']['next']
        with mock.patch.object(station_operation, 'read', return_value={
                'kind': 'scope_change', 'status': 'done', 'run_id': task['run_id']}):
            result = self.apply('readback', {'id': 'next', 'operation_id': next_record['operation_id'],
                'site': next_record['site'], 'issue_key': task['issue_key'], 'comment_id': '124',
                'body': next_record['body'], 'source_ref': 'fixture:jira/comment/124'})
            self.assertEqual('verified', result['publications']['next']['status'])
        self.assertEqual(before, {p.name: p.read_bytes() for p in directory.iterdir()})

    def test_pending_archive_freezes_active_receipt_until_original_retry(self):
        from workflow import station, station_clean
        record = self.publication()
        task = task_store.read_task(self.base)
        request = self.archive_request(task)
        operation = station.execute(self.base, 'archive', task['issue_key'], task['run_id'],
                                    task['_revision'], 'op-pending-archive', request)
        before = quality.state_path(self.base, self.task).read_bytes()
        with self.assertRaisesRegex(ValueError, '归档证据已冻结'):
            self.readback(record)
        self.assertEqual(before, quality.state_path(self.base, self.task).read_bytes())
        resumed = station_clean.execute(self.base, 'archive', task['issue_key'], task['run_id'],
            task['_revision'], 'op-pending-archive', request, jira_readback=self.archive_receipt(operation))
        self.assertEqual('done', resumed['status'])
        self.assertEqual('verified', self.readback(record)['publications']['summary']['status'])

    def test_active_receipt_rejects_unsafe_archive_path(self):
        from workflow import archive_store
        target = archive_store.reserve(self.base, self.task['issue_key'], self.task['run_id'])
        record = self.publication()
        target.rmdir()
        outside = self.base / 'outside'
        outside.mkdir()
        target.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, '归档证据已冻结'):
            self.readback(record)
        target.unlink()
        target.write_text('not a directory')
        with self.assertRaisesRegex(ValueError, '归档证据已冻结'):
            self.readback(record)

    def test_early_unconfirmed_archive_allows_original_readback(self):
        from workflow import station_operation
        record = self.publication()
        self.terminal()
        operation = {"kind": "archive", "status": "running", "phase": "intent", "run_id": self.task["run_id"], "request": {}}
        with mock.patch.object(station_operation, "read", return_value=operation):
            self.assertEqual("verified", self.readback(record)["publications"]["summary"]["status"])

    def test_sync_actions_read_only_and_unknown_keeps_original_record(self):
        from workflow import external_sync
        record = self.publication()
        self.task["facts"]["problem_symptom"] = "补充后的事实"
        self.save_task()
        before = quality.state_path(self.base, self.task).read_bytes()
        first = external_sync.actions(self.base, self.task)
        second = external_sync.actions(self.base, self.task)
        self.assertEqual(first, second)
        action = next(row for row in first["sync_actions"] if row["id"] == "summary")
        self.assertEqual(action["next_action"], "readback")
        self.assertEqual(action["record"]["operation_id"], record["operation_id"])
        self.assertEqual(action["record"]["body"], record["body"])
        self.assertEqual(before, quality.state_path(self.base, self.task).read_bytes())

    def test_takeover_summary_is_read_only_and_completes_existing_publication_flow(self):
        from workflow import external_sync
        self.task['source_prepared'] = True
        self.task['facts']['jira_snapshot'] = {'issue': {'fields': {
            'summary': '任务级资源监控', 'assignee': {'displayName': '测试研发'}}}}
        self.save_task()
        from workflow import jira_watermark
        jira_watermark.state_path(self.base, self.task).unlink(missing_ok=True)
        initial = external_sync.actions(self.base, self.task)
        missing = next(row for row in initial['sync_actions'] if row['kind'] == 'agenticops_version')
        self.assertEqual('read_fields_then_prepare', missing['next_action'])
        initial_marker_id = initial['takeover']['markers']['operation_id']
        with mock.patch('bootstrap.product_version.describe', return_value='v1.fixture'), \
                mock.patch.object(jira_watermark, 'now', return_value='2026-10-27T19:52:44+0800'):
            snapshot = {'site': 'https://tapdata.atlassian.net', 'source_ref': 'fixture:jira/read', 'current_user': {'accountId': 'login-user',
                'displayName': '当前登录研发', 'active': True, 'source_ref': 'fixture:jira/myself'},
                'issue': {'id': '123', 'key': self.task['issue_key'], 'fields': {'issuetype': {'id': '10011'},
                    'customfield_10421': None, 'customfield_10366': None, 'customfield_10462': None, 'customfield_10365': None}}}
            marker = jira_watermark.prepare(self.base, self.task['issue_key'], snapshot)
        progress = external_sync.actions(self.base, self.task)['takeover']
        self.assertEqual('pending', progress['status'])
        self.assertEqual(['markers', 'summary'], progress['remaining'])
        self.assertTrue(progress['independent_read_only_allowed'])
        marker_id = progress['markers']['operation_id']
        self.assertEqual(initial_marker_id, marker_id)
        self.assertEqual('complete', progress['markers']['command']['action'])
        self.assertIn('直接交给 complete 核验', progress['markers']['recovery'])
        snapshot['issue']['fields'].update(marker['expected_fields'])
        readback_time = '2026-10-27T11:52:00.000Z'
        snapshot['issue']['fields']['customfield_10366'] = readback_time
        result = jira_watermark.complete(self.base, self.task['issue_key'], 'unknown', snapshot)
        self.assertEqual('verified', result['outcome'])
        self.assertEqual(readback_time, result['readback_fields']['customfield_10366'])
        self.task = task_store.read_task(self.base)
        report = self.view()
        actions = external_sync.actions(self.base, self.task, report)['sync_actions']
        row = next(item for item in actions if item['kind'] == 'takeover_comment')
        progress = external_sync.actions(self.base, self.task)['takeover']
        self.assertEqual(['summary'], progress['remaining'])
        self.assertEqual(marker_id, progress['markers']['operation_id'])
        self.assertEqual(row['body'], row['draft_command']['payload']['body'])
        self.assertEqual('not_attempted', row['status'])
        for text in ('操作人：当前登录研发', '本次确认的源码来源：', 'tapdata/tapdata：develop'):
            self.assertIn(text, row['body'])
        for text in ('测试研发', '任务级资源监控', 'test-fixture', '记录：', '工位：', self.task['run_id'], str(self.base)):
            self.assertNotIn(text, row['body'])
        self.assertEqual(report, self.view())
        self.assertEqual(actions, external_sync.actions(self.base, self.task, report)['sync_actions'])
        with self.assertRaisesRegex(ValueError, '接管摘要需要正文核验'):
            self.apply('draft', {'id': row['id'], 'body': row['body'], 'delivery_only': True})
        record = self.apply('draft', {'id': row['id'], 'body': row['body']})['publications'][row['id']]
        action = next(item for item in external_sync.actions(self.base, self.task)['sync_actions'] if item['id'] == row['id'])
        self.assertEqual('confirm', action['quality_command']['action'])

        self.apply('confirm', {'id': row['id'], 'digest': record['digest'], 'proof': proof()})
        stale = copy.deepcopy(snapshot)
        stale['issue']['fields']['customfield_10462'] = 'b' * 32
        with self.assertRaisesRegex(ValueError, '归属'):
            self.apply('prepare_write', {'id': row['id'], 'digest': record['digest'], 'takeover_snapshot': stale})
        jira_watermark.complete(self.base, self.task['issue_key'], 'unknown', snapshot)
        stale = copy.deepcopy(snapshot)
        stale['issue']['fields']['customfield_10366'] = '2026-10-27T11:53:00Z'
        with self.assertRaisesRegex(ValueError, '归属'):
            self.apply('prepare_write', {'id': row['id'], 'digest': record['digest'], 'takeover_snapshot': stale})
        jira_watermark.complete(self.base, self.task['issue_key'], 'unknown', snapshot)
        snapshot['issue']['fields']['customfield_10366'] = '2026-10-27T11:52:13.987Z'
        prepare = {'id': row['id'], 'digest': record['digest'], 'takeover_snapshot': snapshot,
                   'comment_transport': {'format': 'literal-html-v1', 'author_account_id': 'assignee-user'}}
        with self.assertRaisesRegex(ValueError, '接管用户'):
            self.apply('prepare_write', prepare)
        prepare['comment_transport']['author_account_id'] = 'login-user'
        prepared = self.apply('prepare_write', prepare)
        record = prepared['publications'][row['id']]
        self.apply('receipt', {'id': row['id'], 'operation_id': record['operation_id'],
                               'result': 'created', 'comment_id': 'takeover-comment'})
        pending = next(item for item in external_sync.actions(self.base, self.task)['sync_actions'] if item['id'] == row['id'])
        self.assertEqual('readback', pending['next_action'])
        self.assertEqual('readback', pending['quality_command']['action'])
        progress = external_sync.actions(self.base, self.task)['takeover']
        self.assertEqual('pending', progress['status'])
        self.assertEqual(record['operation_id'], progress['summary']['operation_id'])
        self.assertEqual(row['body'], pending['record']['body'])
        payload = dict(pending['quality_command']['payload'], comment_id='takeover-comment',
                       body=prepared['native_request']['body'], source_ref='fixture:jira/takeover-comment',
                       author_account_id='login-user')
        self.assertEqual('literal-html-v1', payload['body_representation'])
        for change, error in (({'author_account_id': 'assignee-user'}, '作者'),
                              ({'comment_id': 'wrong-comment'}, '评论 ID'),
                              ({'body': payload['body'].replace('tapdata/tapdata：develop', 'tapdata/tapdata：main')}, '正文')):
            with self.assertRaisesRegex(ValueError, error):
                self.apply('readback', dict(payload, **change))
            self.assertFalse(external_sync.actions(self.base, self.task)['takeover']['steps']['summary'])
        self.apply('readback', payload)
        self.assertFalse(any(item['id'] == row['id'] for item in external_sync.actions(self.base, self.task)['sync_actions']))
        self.assertEqual('complete', external_sync.actions(self.base, self.task)['takeover']['status'])
        changed = copy.deepcopy(snapshot)
        changed['issue']['fields']['customfield_10365'] = 'new-owner-run'
        jira_watermark.complete(self.base, self.task['issue_key'], 'unknown', changed)
        progress = external_sync.actions(self.base, self.task)['takeover']
        self.assertEqual('pending', progress['status'])
        self.assertEqual(['markers'], progress['remaining'])
        self.assertTrue(progress['independent_read_only_allowed'])
        self.assertNotIn('native_request', jira_watermark.prepare(self.base, self.task['issue_key'], changed))


    def takeover_fixture(self):
        from workflow import external_sync, jira_watermark
        self.task['source_prepared'] = True
        self.save_task()
        jira_watermark.state_path(self.base, self.task).unlink(missing_ok=True)
        snapshot = {'site': 'https://tapdata.atlassian.net', 'source_ref': 'fixture:read', 'issue': {'id': '123', 'key': self.task['issue_key'], 'fields': {
            'issuetype': {'id': '10011'}, 'customfield_10421': None, 'customfield_10366': None,
            'customfield_10462': None, 'customfield_10365': None}},
            'current_user': {'accountId': 'login-user', 'displayName': '研发', 'active': True, 'source_ref': 'fixture:myself'}}
        with mock.patch('bootstrap.product_version.describe', return_value='v1.fixture'):
            marker = jira_watermark.prepare(self.base, self.task['issue_key'], snapshot)
        snapshot['issue']['fields'].update(marker['expected_fields'])
        jira_watermark.complete(self.base, self.task['issue_key'], 'unknown', snapshot)
        self.task = task_store.read_task(self.base)
        row = next(item for item in external_sync.actions(self.base, self.task)['sync_actions'] if item['kind'] == 'takeover_comment')
        return snapshot, row

    def test_takeover_deferred_and_stale_drafts_have_executable_resume(self):
        from workflow import external_sync
        snapshot, row = self.takeover_fixture()
        record = self.apply('draft', row['draft_command']['payload'])['publications'][row['id']]
        self.apply('confirm', {'id': row['id'], 'digest': record['digest'], 'proof': proof()})
        record = self.apply('prepare_write', {'id': row['id'], 'digest': record['digest'], 'takeover_snapshot': snapshot})['publications'][row['id']]
        self.apply('receipt', {'id': row['id'], 'operation_id': record['operation_id'], 'result': 'deferred', 'reason': '请求未发送'})
        action = next(a for a in external_sync.actions(self.base, self.task)['sync_actions'] if a['id'] == row['id'])
        self.assertIn('draft_command', action)
        self.apply('draft', action['draft_command']['payload'])
        self.task['facts']['problem_symptom'] = '新的准入事实'
        self.save_task()
        action = next(a for a in external_sync.actions(self.base, self.task)['sync_actions'] if a['id'] == row['id'])
        self.assertIn('draft_command', action)
        self.assertNotIn('quality_command', action)
        self.apply('draft', action['draft_command']['payload'])

    def test_takeover_blocked_markers_do_not_offer_prepare_write(self):
        from workflow import external_sync, jira_watermark
        snapshot, row = self.takeover_fixture()
        record = self.apply('draft', row['draft_command']['payload'])['publications'][row['id']]
        self.apply('confirm', {'id': row['id'], 'digest': record['digest'], 'proof': proof()})
        changed = copy.deepcopy(snapshot)
        changed['issue']['fields']['customfield_10365'] = 'other-run'
        jira_watermark.complete(self.base, self.task['issue_key'], 'unknown', changed)
        action = next(a for a in external_sync.actions(self.base, self.task)['sync_actions'] if a['id'] == row['id'])
        self.assertEqual('manual_handoff', action['next_action'])
        self.assertNotIn('quality_command', action)
        self.assertNotIn('draft_command', action)

    def test_takeover_lost_coordination_and_frozen_receipts_offer_no_commands(self):
        from workflow import external_sync, jira_watermark, archive_store
        snapshot, row = self.takeover_fixture()
        record = self.apply('draft', row['draft_command']['payload'])['publications'][row['id']]
        self.apply('confirm', {'id': row['id'], 'digest': record['digest'], 'proof': proof()})
        changed = copy.deepcopy(snapshot)
        changed['issue']['fields']['customfield_10365'] = 'new-owner-run'
        jira_watermark.complete(self.base, self.task['issue_key'], 'unknown', changed)
        action = next(a for a in external_sync.actions(self.base, self.task)['sync_actions'] if a['id'] == row['id'])
        self.assertEqual('manual_handoff', action['next_action'])
        self.assertNotIn('quality_command', action)
        self.assertNotIn('draft_command', action)
        jira_watermark.complete(self.base, self.task['issue_key'], 'unknown', snapshot)
        record = self.apply('prepare_write', {'id': row['id'], 'digest': record['digest'], 'takeover_snapshot': snapshot})['publications'][row['id']]
        self.terminal()
        target = archive_store.reserve(self.base, self.task['issue_key'], self.task['run_id'])
        (target / 'record.json').write_text('{}')
        action = next(a for a in external_sync.actions(self.base, self.task)['sync_actions'] if a['id'] == row['id'])
        self.assertEqual('maintenance_handoff', action['next_action'])
        self.assertNotIn('quality_command', action)
        self.assertNotIn('draft_command', action)

    def test_non_checkpoint_mode_does_not_invent_unfinishable_summary(self):
        from workflow import external_sync
        snapshot, row = self.takeover_fixture()
        rules = dict(quality.config(self.base, self.task), publication_mode='deferred-summary')
        with mock.patch.object(quality, 'config', return_value=rules):
            view = external_sync.actions(self.base, self.task)
        self.assertFalse(view['takeover']['summary']['required'])
        self.assertEqual('complete', view['takeover']['status'])
        self.assertFalse(any(w['kind'] == 'takeover_summary' for w in view['warnings']))

    def test_takeover_summary_needs_preflight_sources_not_source_prepared_flag(self):
        from workflow import external_sync
        self.task['source_prepared'] = False
        self.task['engineering_baseline'] = {'status': 'resolving'}
        self.assertFalse(any(item['kind'] == 'takeover_comment'
            for item in external_sync.actions(self.base, self.task)['sync_actions']))

    def test_historical_checkpoints_return_complete_body_and_stable_id(self):
        from workflow import external_sync
        self.plan()
        self.select()
        self.checkpoint("q1-intake")
        self.checkpoint("q2-plan")
        report = self.view()
        actions = external_sync.actions(self.base, self.task, report)["sync_actions"]
        for cp in ("q1-intake", "q2-plan"):
            row = next(row for row in actions if row.get("checkpoint") == cp)
            self.assertEqual(row["body"], report["checkpoints"][cp]["publication_body"])
        self.assertEqual(actions, external_sync.actions(self.base, self.task, report)["sync_actions"])

    def test_post_write_display_failure_does_not_report_write_failed(self):
        with mock.patch.object(quality, "report", side_effect=ValueError("report unavailable")):
            result = quality.apply(self.base, "TAP-123", self.task["run_id"], 0,
                {"action": "draft", "payload": {"id": "summary", "body": "尚未验证"}})
        self.assertEqual(result["local_write"], "committed")
        self.assertEqual(quality.load(self.base, self.task)["revision"], 1)

    def test_previous_run_unknown_comment_has_explicit_maintenance_action(self):
        from workflow import external_sync
        record = self.publication()
        original_run = self.task["run_id"]
        original_path = quality.state_path(self.base, self.task)
        before = original_path.read_bytes()
        self.task["run_id"] = "run-fedcba987654"
        self.save_task()
        result = external_sync.actions(self.base, self.task)
        row = next(row for row in result["sync_actions"] if row["run_id"] == original_run)
        self.assertEqual(row["next_action"], "maintenance_handoff")
        self.assertEqual(row["record"]["operation_id"], record["operation_id"])
        self.assertEqual(before, original_path.read_bytes())


class FileDigestTests(unittest.TestCase):
    def test_bounded_reads_keep_exact_digest_and_legacy_api(self):
        import hashlib
        import io
        from workflow.file_digest import sha256_file
        from workflow import verification
        self.assertIs(verification.file_hash, sha256_file)
        for data in (b"", b"small", b"content" * (512 * 1024)):
            sizes = []
            class BoundedStream(io.BytesIO):
                def read(self, size=-1):
                    sizes.append(size)
                    if not 0 < size <= 1024 * 1024:
                        raise AssertionError("文件摘要必须分块读取")
                    return super().read(size)
            with self.subTest(length=len(data)), mock.patch.object(Path, "open", return_value=BoundedStream(data)):
                self.assertEqual(hashlib.sha256(data).hexdigest(), sha256_file("fixture"))
            self.assertTrue(sizes)

    def test_missing_file_is_not_an_empty_digest(self):
        from workflow.file_digest import sha256_file
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(FileNotFoundError):
                sha256_file(Path(directory) / "missing")


PR_BODY_FIXTURE = "## 变更\n\n- 使用 `$collStats` 与 `$(touch forbidden)`\n- 中文、反引号 `cmd`\n\n## 验证\n\n```text\n\\n 是合法示例\n```\n"


class PrBodyTest(unittest.TestCase):
    def snapshot(self, body=PR_BODY_FIXTURE, **values):
        return dict({"number": 932, "url": "https://github.com/tapdata/tapdata-connectors/pull/932",
                     "body": body}, **values)

    def compare(self, actual=PR_BODY_FIXTURE, expected=PR_BODY_FIXTURE):
        return pr_body.compare(expected, self.snapshot(actual), "tapdata/tapdata-connectors", 932)

    def test_exact_content_and_crlf_only_normalization(self):
        self.assertTrue(self.compare()["matched"])
        self.assertTrue(self.compare(PR_BODY_FIXTURE.replace("\n", "\r\n"))["matched"])
        for changed in (PR_BODY_FIXTURE.rstrip(), PR_BODY_FIXTURE + "\n", PR_BODY_FIXTURE.replace("$collStats", ""),
                        PR_BODY_FIXTURE.replace("\n", r"\n"), PR_BODY_FIXTURE.replace("- 中文", "-  中文")):
            with self.subTest(changed=changed):
                self.assertIn("body_mismatch", self.compare(changed)["errors"])

    def test_three_incident_shapes_warn_without_automatic_repair(self):
        samples = [r"## 变更\n- MongoDB 6+ 使用  聚合\n\n## 验证\n- MongodbUtilTest：4/4 通过",
                   r"## 变更\n- TM 分流 collStats 与 \n- 保持契约\n\n## 验证\n- 55/55",
                   r"## 变更\n- MongoDBIMap 分流 collStats 与 \n- 保持契约\n\n## 验证\n- 1/1"]
        for body in samples:
            with self.subTest(body=body):
                result = pr_body.preflight(body)
                self.assertTrue(result["ok"])
                self.assertEqual(0, result["actual_newlines"])
                self.assertTrue(result["warnings"])
                self.assertEqual(1, result["warnings"][0]["line"])

    def test_literal_escape_examples_remain_valid(self):
        body = "```text\n## 示例\\n- 示例条目\n```\n"
        result = self.compare(body, body)
        self.assertTrue(result["matched"])
        self.assertTrue(result["warnings"])
        self.assertEqual(2, result["warnings"][0]["line"])

    def test_target_identity(self):
        for key, value in [("number", 933), ("number", "932"), ("number", True),
                           ("url", "https://github.com/other/repo/pull/932"),
                           ("url", "https://github.com/tapdata/tapdata-connectors/pull/933"),
                           ("url", "https://evil.example/tapdata/tapdata-connectors/pull/932"),
                           ("url", "http://github.com/tapdata/tapdata-connectors/pull/932"),
                           ("url", "https://user@github.com/tapdata/tapdata-connectors/pull/932"),
                           ("url", "https://github.com/tapdata/tapdata-connectors/pull/932?x=1")]:
            snapshot = self.snapshot()
            snapshot[key] = value
            with self.subTest(key=key, value=value):
                self.assertFalse(pr_body.compare(PR_BODY_FIXTURE, snapshot, "tapdata/tapdata-connectors", 932)["ok"])
        snapshot = {"number": 111, "url": "https://git.example/Tapdata/Hazelcast/pull/111", "body": PR_BODY_FIXTURE}
        self.assertTrue(pr_body.compare(PR_BODY_FIXTURE, snapshot, "tapdata/hazelcast", 111, "git.example")["ok"])

    def test_invalid_or_missing_body_and_target(self):
        for key in ("number", "url", "body"):
            snapshot = self.snapshot()
            del snapshot[key]
            self.assertFalse(pr_body.compare(PR_BODY_FIXTURE, snapshot, "tapdata/tapdata-connectors", 932)["ok"])
        for body in (None, {}, [], 3):
            self.assertFalse(self.compare(body)["ok"])
        for body in ("", " \n", "a\x00b", "a\rb", "\ufeff正文"):
            self.assertFalse(pr_body.preflight(body)["ok"])

    def run_cli(self, args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = pr_body.main(args)
        return code, json.loads(output.getvalue())

    def test_cli_json_decoding_failures_and_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            body = root / "body.md"
            snapshot = root / "readback.json"
            state = root / "current-task.json"
            body.write_bytes(PR_BODY_FIXTURE.encode("utf-8"))
            snapshot.write_text(json.dumps(self.snapshot()), encoding="utf-8")
            state.write_bytes(b'{"revision":42}')
            before = {path.name: path.read_bytes() for path in root.iterdir()}
            args = ["compare", "--body-file", str(body), "--readback", str(snapshot),
                    "--repository", "tapdata/tapdata-connectors", "--pr", "932"]
            self.assertEqual(0, self.run_cli(args)[0])
            self.assertEqual(before, {path.name: path.read_bytes() for path in root.iterdir()})
            snapshot.write_text(json.dumps(self.snapshot(PR_BODY_FIXTURE.replace("\n", r"\n"))), encoding="utf-8")
            code, result = self.run_cli(args)
            self.assertEqual(3, code)
            self.assertNotIn("$collStats", json.dumps(result))
            for invalid in ('{"number":932,"number":933}', '{', 'null', '[]'):
                snapshot.write_text(invalid, encoding="utf-8")
                self.assertEqual(4, self.run_cli(args)[0])
            snapshot.unlink()
            self.assertEqual(4, self.run_cli(args)[0])
            body.write_bytes(b'\xff')
            self.assertEqual(4, self.run_cli(["preflight", "--body-file", str(body)])[0])
            body.write_bytes(b'')
            self.assertEqual(3, self.run_cli(["preflight", "--body-file", str(body)])[0])

    def test_body_file_crosses_shell_without_interpretation(self):
        # 假 gh 仅读取 --body-file；不使用网络、不创建 PR。
        reader = "import pathlib,sys; print(pathlib.Path(sys.argv[sys.argv.index('--body-file')+1]).read_text(), end='')"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "body with spaces.md"
            path.write_bytes(PR_BODY_FIXTURE.encode("utf-8"))
            for name in ("bash", "zsh"):
                shell = shutil.which(name)
                if not shell:
                    continue
                with self.subTest(shell=name):
                    command = 'gh() { "$1" -c "$2" "${@:3}"; }; gh "$1" "$2" pr create --body-file "$3"'
                    result = subprocess.run([shell, "-c", command, "test", sys.executable, reader, str(path)],
                                            cwd=directory, capture_output=True, text=True, check=True)
                    self.assertEqual(PR_BODY_FIXTURE, result.stdout)
                    self.assertFalse((Path(directory) / "forbidden").exists())



if __name__ == "__main__":
    unittest.main(verbosity=2)

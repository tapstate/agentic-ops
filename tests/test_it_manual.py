"""AO-287：真实质量归约与 Jira 回读夹具验证，不把夹具当外部联调。"""
import copy
import json
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from workflow import it_manual, pr_ready, quality, quality_contract, test_coverage, verification
import test_quality as fixtures
from test_quality import proof


class ManualClosureTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.TestCoverageClosureTests()
        fixture.setUp()
        for name in ('repo', 'head', 'row', 'ctx', 'result', 'material', 'task', 'packet', 'version'):
            setattr(self, name, copy.deepcopy(getattr(fixture, name)))
        self.rules = json.loads((ROOT / 'projects/tapdata/quality.json').read_text())
        self.policy = it_manual.config(self.rules)
        self.ctx.update(issue_key='TAP-123', run_id='run-fixture')
        self.ctx['facts']['fix_plan']['integration_tests'] = [self.row]
        self.material['results'] = [self.result]
        self.model = {'items': {}, 'checkpoints': {}, 'publications': {}}
        self.row.update(level='L3', framework_supported=False)
        self.row['cases'][0]['manual_item'] = 'manual-one'
        self.result.update(level='L3', result='NOT_RUN')
        self.result['case_coverage'].update(status='missing', framework_supported=False,
            cases=[{'id': 'behavior', 'status': 'missing', 'result': 'NOT_RUN', 'report_ref': 'fixture:unsupported'}])
        plan = {'id': 'manual-one', 'checkpoint': 'q4-acceptance', 'timing': 'after_fix',
            'case_ref': 'TAP-456', 'case_version': 'jira-v1', 'case_status': 'existing',
            'method': 'manual', 'repository': self.repo, 'target_revision': self.head,
            'criterion': '目标业务行为符合预期', 'steps': '准备输入，执行操作，核对预期输出',
            'expected_result': 'PASS', 'scope': self.row['scope']}
        self.apply('item', {'plan': plan, 'reason': '手动验证目标场景'})
        item = self.model['items']['manual-one']
        self.apply('select', {'item_id': 'manual-one', 'digest': quality.plan_digest(item,self.rules,self.ctx), 'proof': proof()})
        execution = {k: plan[k] for k in ('case_ref','case_version','method','repository','target_revision')}
        execution.update(id='run-one', origin='manual', source_ref='fixture:manual-evidence',
            environment='fixture', observed_at=proof()['at'], raw_result='PASS', failure_kind='none', observation='实际观察符合预期')
        self.apply('execute', {'item_id':'manual-one','execution':execution})
        self.apply('decide', {'item_id':'manual-one','digest':quality.item_digest(item,self.rules,self.ctx),
            'decision':{'outcome':'accept','evidence_id':'run-one','reason':'人工核对结果','proof':proof()}})
        observation = {'source_ref':'fixture:jira-readback','observed_at':proof()['at'],'business_issues':['TAP-123']}
        self.follow = {'scope':self.row['scope'],'level':'L3', 'tests':[
            dict(observation,key='TAP-456',url=self.policy['jira_base_url']+'/browse/TAP-456',test_type='Manual',case_version='jira-v1',
                 definition_refs={k:'fixture:jira-definition#'+k for k in
                     ('goal','preconditions','steps','input_data','expected_result','cleanup')})],
            'task':dict(observation,key='TAP-789',url=self.policy['jira_base_url']+'/browse/TAP-789',
                assignee_account_id=self.policy['assignee_account_id'],manual_tests=['TAP-456'],
                reason='框架缺少该场景能力',dedup_ref='fixture:按场景搜索结果并核验后复用')}
        self.local = copy.deepcopy(self.material)
        self.local.update(kind='local',it_followups=[self.follow])
        self.local['results']=[{'scope':self.row['scope'],'result':'PASS','tests':1,'failures':0,'errors':0,'skipped':0,'report_ref':'fixture:local'}]
        self.linked_tests = [dict(self.follow['tests'][0], method='manual')]
        self.refresh()

    def apply(self, action, payload):
        command={'action':action,'payload':payload}
        quality_contract.validate(command,'quality-action.schema.json')
        quality.reduce(self.model,command,self.rules,self.ctx)

    def refresh(self):
        self.apply('verification',self.local)
        self.apply('verification',self.material)
        self.packet['pull_requests'][0]['body'] = test_coverage.summary(
            [self.row], self.material, self.version, self.model, self.policy, ctx=self.ctx, rules=self.rules,
            current_tests={test['key']: test for test in self.linked_tests})

    def publication(self):
        return test_coverage.publication_problems(self.task, self.packet, self.model, self.ctx, self.rules, self.version,
                                                  linked_tests=self.linked_tests)

    def problems(self):
        return self.publication()[0]

    def test_complete_l3_manual_path_reuses_execution_and_jira_and_preserves_automation_gap(self):
        self.assertEqual([],it_manual.closure_problems(self.model,self.ctx,self.rules))
        self.assertEqual([],self.problems())
        body=self.packet['pull_requests'][0]['body']
        for value in ('TAP-456','TAP-789','自动化待补','结果 PASS','fixture:manual-evidence'):
            self.assertIn(value,body)
        self.assertEqual('NOT_RUN',self.result['result'])
        self.packet['issues']='old GitHub field is no longer required'
        self.assertEqual([],self.problems())

    def test_pr_summary_requires_current_manual_execution_after_withdrawal(self):
        boundary = proof()['at']
        self.ctx.update(withdrawn_repositories=['tapdata/tapdata-manager'],
                        execution_scope_revisions={'manual-one': 'after-withdrawal'},
                        execution_scope_boundaries={'manual-one': boundary},
                        replan_items={'manual-one': 'after-withdrawal'})
        self.refresh()
        problems, summaries = self.publication()
        self.assertTrue(any('手动验证尚无当前有效通过确认' in reason for reason in problems), problems)
        self.assertIn('结果 待核验', summaries[self.repo])
        self.assertNotIn('fixture:manual-evidence', summaries[self.repo])

        item = self.model['items']['manual-one']
        self.apply('select', {'item_id': 'manual-one', 'digest': quality.plan_digest(item, self.rules, self.ctx), 'proof': proof()})
        stamp = proof()['at']
        executed = dict(item['executions'][0], id='after-withdrawal', source_ref='fixture:current-manual',
                        executed_at=stamp, observed_at=stamp)
        self.apply('execute', {'item_id': 'manual-one', 'execution': executed})
        self.apply('decide', {'item_id': 'manual-one', 'digest': quality.item_digest(item, self.rules, self.ctx),
                              'decision': {'outcome': 'accept', 'evidence_id': 'after-withdrawal',
                                           'reason': '确认新范围报告', 'proof': proof()}})
        _, summaries = self.publication()
        self.assertIn('结果 PASS', summaries[self.repo])
        self.assertIn('fixture:current-manual', summaries[self.repo])

    def test_pr_summary_withholds_old_report_when_jira_manual_version_changes(self):
        test = self.follow['tests'][0]
        test['case_version'] = 'jira-v2'
        self.refresh()
        problems, summaries = self.publication()
        self.assertTrue(any('缺少有效 Manual 用例版本' in reason for reason in problems), problems)
        self.assertIn('结果 待核验', summaries[self.repo])
        self.assertNotIn('fixture:manual-evidence', summaries[self.repo])

    def test_pr_ready_uses_live_jira_version_for_manual_summary(self):
        from bootstrap import product_version
        from workflow import external_sync, project_rules, repair_delivery

        task = dict(self.task, issue_key='TAP-123', run_id=self.ctx['run_id'], stage='ci_validation')
        snapshot = {'source_ref': 'fixture:live-jira', 'issue': {'key': task['issue_key'], 'fields': {'issuelinks': [{
            'type': {'outward': 'is tested by'}, 'outwardIssue': {'key': 'TAP-456', 'fields': {'issuetype': {'name': 'Test'}}},
        }]}}, 'linked_test_details': [copy.deepcopy(self.follow['tests'][0])]}
        item = self.model['items']['manual-one']
        report = {'items': {'manual-one': quality.item_view(item, self.rules, self.ctx)}}
        check_quality = pr_ready.quality_problems
        with ExitStack() as stack:
            for owner, name, value in (
                (pr_ready.task_store, 'read_task', task), (pr_ready, 'submission_input', self.packet),
                (quality, 'load', {}), (quality, 'context', self.ctx), (quality, 'config', self.rules),
                (quality, 'replay', self.model), (quality, 'report', report),
                (pr_ready, 'quality_problems', []), (pr_ready, 'ci_problems', []),
                (pr_ready.jira_status, 'load_state', {'attempts': {}}),
                (pr_ready.jira_status, 'config', {'attempts': {}}),
                (product_version, 'describe', self.version), (project_rules, 'product_root_from_station', ROOT),
                (external_sync, 'warnings', []), (repair_delivery, 'impact_problems', []),
            ):
                stack.enter_context(mock.patch.object(owner, name, return_value=value))
            accepted = pr_ready.check_snapshot(ROOT, task['issue_key'], snapshot)
            self.assertTrue(accepted['checks']['linked_test_tasks']['passed'])
            self.assertIn('fixture:manual-evidence', accepted['required_pr_summaries'][self.repo])
            old = snapshot['linked_test_details'][0]
            changed = dict(old, case_version='jira-v2')
            links = snapshot['issue']['fields']['issuelinks']
            unrelated = copy.deepcopy(links[0])
            unrelated['outwardIssue']['key'] = 'TAP-999'
            links.append(unrelated)
            partial = pr_ready.check_snapshot(ROOT, task['issue_key'], snapshot)
            self.assertFalse(partial['preflight_ready'])
            self.assertTrue(any('TAP-999' in problem for problem in partial['checks']['linked_test_tasks']['problems']))
            self.assertIn('fixture:manual-evidence', partial['required_pr_summaries'][self.repo])
            taptest_link = copy.deepcopy(unrelated)
            taptest_link['outwardIssue']['key'] = 'TAP-888'
            links.append(taptest_link)
            snapshot.update(run_id=task['run_id'], observed_at=proof()['at'], linked_test_details=[
                old, dict(old, key='TAP-888', test_type='TapTest', status={'name': 'Tests Passed'}, updated=proof()['at'])])
            with mock.patch.object(pr_ready, 'quality_problems', side_effect=check_quality):
                partial = pr_ready.check_snapshot(ROOT, task['issue_key'], snapshot)
            self.assertFalse(partial['checks']['task_checks']['passed'])
            self.assertFalse(partial['preflight_ready'])
            self.assertIn('fixture:manual-evidence', partial['required_pr_summaries'][self.repo])
            snapshot['linked_test_details'] = [old]
            links.pop()
            links.pop()
            conflicting = copy.deepcopy(links[0])
            conflicting['outwardIssue']['fields']['issuetype']['name'] = 'Task'
            links.append(conflicting)
            mismatched_link = pr_ready.check_snapshot(ROOT, task['issue_key'], snapshot)
            self.assertFalse(mismatched_link['preflight_ready'])
            self.assertNotIn('fixture:manual-evidence', mismatched_link['required_pr_summaries'][self.repo])
            links.pop()
            for details in ([changed], [old, changed], [dict(old, case_version=''), old], []):
                with self.subTest(details=details):
                    snapshot['linked_test_details'] = details
                    stale = pr_ready.check_snapshot(ROOT, task['issue_key'], snapshot)
                    self.assertFalse(stale['checks']['linked_test_tasks']['passed'])
                    self.assertIn('结果 待核验', stale['required_pr_summaries'][self.repo])
                    self.assertNotIn('fixture:manual-evidence', stale['required_pr_summaries'][self.repo])

            confirmed_other_item = copy.deepcopy(report['items']['manual-one'])
            confirmed_other_item['plan']['case_version'] = 'jira-v2'
            report['items']['manual-v2-alias'] = confirmed_other_item
            snapshot['linked_test_details'] = [changed]
            with_other_item = pr_ready.check_snapshot(ROOT, task['issue_key'], snapshot)
            self.packet['pull_requests'][0]['body'] = with_other_item['required_pr_summaries'][self.repo]
            still_stale = pr_ready.check_snapshot(ROOT, task['issue_key'], snapshot)
            self.assertTrue(still_stale['checks']['linked_test_tasks']['passed'])
            self.assertFalse(still_stale['checks']['pr_publication']['passed'])

            self.rules['pr_ready']['require_linked_test_tasks'] = False
            snapshot['issue']['fields']['issuelinks'] = []
            snapshot['linked_test_details'] = []
            missing = pr_ready.check_snapshot(ROOT, task['issue_key'], snapshot)
            self.packet['pull_requests'][0]['body'] = missing['required_pr_summaries'][self.repo]
            still_missing = pr_ready.check_snapshot(ROOT, task['issue_key'], snapshot)
            self.assertTrue(still_missing['checks']['linked_test_tasks']['passed'])
            self.assertFalse(still_missing['checks']['pr_publication']['passed'])

    def test_pr_summary_does_not_publish_old_pass_after_accepting_current_failure_risk(self):
        item = self.model['items']['manual-one']
        execution = dict(item['executions'][0], id='current-fail', raw_result='FAIL', failure_kind='assertion',
                         source_ref='fixture:current-fail')
        self.apply('execute', {'item_id': 'manual-one', 'execution': execution})
        self.apply('decide', {'item_id': 'manual-one', 'digest': quality.item_digest(item, self.rules, self.ctx),
                              'decision': {'outcome': 'accept_risk', 'evidence_id': 'run-one', 'reason': '保留风险',
                                           'owner': 'tester', 'follow_up': '调查失败后重测', 'proof': proof()}})
        _, summaries = self.publication()
        self.assertIn('结果 FAIL', summaries[self.repo])
        self.assertIn('fixture:current-fail', summaries[self.repo])
        self.assertNotIn('fixture:manual-evidence', summaries[self.repo])

    def test_supported_and_unsupported_l1_l2(self):
        for level in ('L1','L2'):
            self.row['level']=self.result['level']=self.follow['level']=level
            self.refresh(); self.assertEqual([],self.problems())
        self.row['framework_supported']=True
        self.result['case_coverage']['framework_supported']=True
        self.refresh(); self.assertTrue(self.problems())

    def test_l3_cannot_claim_framework_supported_or_automated_pass(self):
        self.row['framework_supported']=True
        self.assertTrue(verification.plan_problems(self.rules,self.ctx))
        self.row['framework_supported']=False
        self.result['result']='PASS'; self.result.update(tests=1,failures=0,errors=0,skipped=0)
        self.refresh(); self.assertTrue(self.problems())

    def test_concentrated_diagnostics_and_partial_repair(self):
        self.follow['task'].update(assignee_account_id='wrong',manual_tests=[],reason='',dedup_ref='')
        self.follow['tests'][0]['case_version']='stale'
        self.refresh(); problems=self.problems()
        for word in (self.policy['assignee_account_id'], '全部手动', 'reason', 'dedup_ref', '版本'):
            self.assertTrue(any(word in p for p in problems),problems)
        self.follow['task']['assignee_account_id']=self.policy['assignee_account_id']
        self.refresh(); problems=self.problems()
        self.assertFalse(any('兼容任务未分派' in p for p in problems)); self.assertTrue(problems)

    def test_failure_unexecuted_and_risk_acceptance_never_complete_manual_path(self):
        item=self.model['items']['manual-one']
        for raw in ('FAIL','NOT_RUN','UNKNOWN','SKIPPED'):
            item['executions'][-1]['raw_result']=raw
            self.assertTrue(self.problems(),raw)
        item['executions'][-1]['raw_result']='PASS'
        item['decision']['decision']['outcome']='accept_risk'
        self.assertTrue(self.problems())

    def test_case_definition_completeness_is_independent_of_execution(self):
        test = self.follow['tests'][0]
        original = copy.deepcopy(test['definition_refs'])
        for field in original:
            test['definition_refs'] = dict(original, **{field: ' '})
            self.refresh()
            self.assertTrue(any(field in error for error in self.problems()), field)
        test['definition_refs'] = original
        self.refresh()
        self.assertEqual([], self.problems())
        before = copy.deepcopy(test)
        item = self.model['items']['manual-one']
        execution = dict(item['executions'][-1], id='run-two', observation='再次验证通过')
        self.apply('execute', {'item_id':'manual-one', 'execution':execution})
        self.assertEqual(before, test)
        self.assertEqual(['run-one','run-two'], [e['id'] for e in item['executions']])
        self.assertTrue(self.problems())  # 新执行需要重新确认，不继承旧确认。

    def test_q2_requires_mapping_but_not_future_jira_or_execution(self):
        self.model['verification']={}
        self.model['items']['manual-one']['executions']=[]
        self.assertEqual([],it_manual.closure_problems(self.model,self.ctx,self.rules,planning=True))
        self.assertTrue(it_manual.closure_problems(self.model,self.ctx,self.rules))
        self.row['cases'][0].pop('manual_item')
        self.assertTrue(it_manual.closure_problems(self.model,self.ctx,self.rules,planning=True))

    def test_versions_case_changes_and_duplicate_snapshots_invalidate(self):
        original=copy.deepcopy(self.ctx)
        self.ctx['repositories'][self.repo]['live_revision']='b'*40
        self.assertTrue(self.problems()); self.ctx=original
        self.follow['tests'][0]['business_issues']=[]
        self.refresh(); self.assertTrue(self.problems())
        self.follow['tests'][0]['business_issues']=['TAP-123']
        self.local['it_followups'].append(copy.deepcopy(self.follow))
        self.refresh(); self.assertTrue(self.problems())

    def test_recovery_read_is_idempotent_and_missing_or_unknown_write_does_not_pass(self):
        before=copy.deepcopy(self.model)
        for _ in range(2): self.assertEqual([],self.problems())
        self.assertEqual(before,self.model)
        self.follow['task'].pop('source_ref'); self.refresh()
        self.assertTrue(self.problems())

    def test_function_and_defect_use_same_closure_policy(self):
        feature=json.loads((ROOT/'projects/tapdata/quality-feature.json').read_text())
        self.assertEqual(self.policy,it_manual.config(feature))
        self.ctx['facts']['implementation_plan']=self.ctx['facts']['fix_plan']
        self.rules=feature
        # 规则改变使旧选择/确认失效，不能继承成新规则 PASS。
        self.assertTrue(it_manual.closure_problems(self.model,self.ctx,self.rules))

    def test_supported_ci_gap_keeps_explicit_disposition_without_claiming_closure(self):
        self.row.update(level='L1',framework_supported=True)
        self.result.update(level='L1',result='NOT_RUN')
        self.result['case_coverage'].update(status='covered',framework_supported=True,
            cases=[{'id':'behavior','status':'written','case_ref':'fixture:case@sha',
                    'result':'NOT_RUN','report_ref':'fixture:ci-not-triggered'}])
        self.refresh()
        self.assertTrue(verification.problems(self.model,self.ctx,['ci'],self.rules))
        self.result['decision']={'reason':'CI 环境不可用','uncovered':self.row['scope'],'level':'L1',
            'follow_up':'恢复后补跑','proof':proof()}
        self.refresh()
        self.assertEqual([],verification.problems(self.model,self.ctx,['ci'],self.rules))
        self.assertEqual([],self.problems())
        self.assertIn('测试闭环未完成',self.packet['pull_requests'][0]['body'])
        self.assertEqual('NOT_RUN',self.result['result'])
        self.result['result']='FAIL'; self.result['case_coverage']['cases'][0]['result']='FAIL'
        self.refresh(); self.assertTrue(self.problems())
        self.result['failure_kind']='environment'
        self.refresh(); self.assertEqual([],self.problems())

    def test_q4_gate_includes_missing_followup_and_repairs_without_changing_results(self):
        self.follow['task']['assignee_account_id']='wrong'
        self.refresh()
        view=quality.checkpoint_view(self.model,'q4-acceptance',self.rules,self.ctx)
        self.assertTrue(any('兼容任务未分派' in p for p in view['problems']))
        self.follow['task']['assignee_account_id']=self.policy['assignee_account_id']
        self.refresh()
        view=quality.checkpoint_view(self.model,'q4-acceptance',self.rules,self.ctx)
        self.assertFalse(any('兼容任务未分派' in p for p in view['problems']))

    def test_invalid_jira_list_is_reported_not_crashed(self):
        self.follow['tests'][0]['business_issues']=None
        self.follow['task']['business_issues']=None
        self.refresh(); self.assertTrue(self.problems())
        self.follow['tests']=None
        self.refresh(); self.assertTrue(self.problems())


if __name__=='__main__': unittest.main()

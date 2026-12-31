"""Read-only adoption, scoped blockers and independently recoverable field writes."""
import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from workflow import acceptance_checklist, execution, jira_backfill, jira_merged, jira_status, jira_watermark, quality, station, station_context, task_store
from station_fixture import initialize_station, ownership_snapshot, save_task, tapdata_source

ISSUE = 'TAP-90001'
REPO = 'tapdata/tapdata-web'
TARGET = REPO + '@develop'
SHA, BASE, TREE = 'b' * 40, 'a' * 40, 'c' * 40
FIELD = 'customfield_10093'


def time_ago(seconds=5):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def confirmation(digest):
    return {'digest': digest, 'proof': {'actor': 'fixture-user', 'source': 'user_message',
        'reference': 'fixture:current-decision', 'at': time_ago()}}


def issue_snapshot(base, issue=ISSUE, issue_id='90001', kind='10010'):
    snapshot = ownership_snapshot(base, issue)
    snapshot['issue']['id'] = issue_id
    fields = snapshot['issue']['fields']
    fields.update(project={'key': 'TAP'}, issuetype={'id': kind, 'name': '任务'}, labels=[], issuelinks=[], updated=time_ago(60))
    fields['customfield_10413'] = {'id': '10653', 'value': 'Approved'}
    fields['customfield_10414'] = {'id': '10657', 'value': 'Accepted with Disclosed Limitations'}
    return snapshot


def code_candidate():
    row = {'repository': REPO, 'work_branch': 'engineer/hotfix/verify-widget.7', 'base_branch': 'develop',
           'base_sha': BASE, 'head_sha': SHA, 'head_tree': TREE, 'tree_source_ref': 'fixture:git/tree',
           'source_ref': 'fixture:git/head', 'target_contained': True, 'target_check_ref': 'fixture:merge-base'}
    row['pr'] = {'number': 76, 'url': 'https://github.com/tapdata/tapdata-web/pull/76', 'repository': REPO,
                 'head_repository': REPO, 'state': 'OPEN', 'draft': True, 'head_sha': SHA,
                 'base_ref': 'develop', 'head_ref': row['work_branch'], 'source_ref': 'fixture:github/pr',
                 'checks': {'head_sha': SHA, 'state': 'SUCCESS', 'count': 1, 'source_ref': 'fixture:github/checks'},
                 'verification_summary': {'head_sha': SHA, 'source_ref': 'fixture:github/current-pr-body',
                                          'coverage_ref': 'fixture:github/current-pr-report-links'}}
    return row


def criterion(key, kind, target=TARGET, method='unit'):
    return {'id': key, 'target': target, 'kind': kind, 'assertion': '核对 ' + key, 'case_ref': key,
            'case_version': 'v1', 'method': method, 'environment': 'fixture:isolated-environment'}


def observation(case, revision=SHA, origin='local_node', repository=REPO, dependencies=None, raw='PASS'):
    return {'criterion_id': case['id'], 'execution': {'id': case['id'], 'case_ref': case['case_ref'],
             'case_version': case['case_version'], 'method': case['method'], 'repository': repository,
             'target_revision': revision, 'dependency_revisions': dependencies or {}, 'origin': origin,
             'source_ref': 'fixture:original-execution', 'environment': case['environment'],
             'executed_at': time_ago(60), 'observed_at': time_ago(), 'raw_result': raw,
             'failure_kind': 'assertion' if raw == 'FAIL' else 'none', 'observation': '原始断言结果'},
            'counts': {'tests': 1, 'failures': int(raw == 'FAIL'), 'errors': 0, 'skipped': 0}}


class ExternalAcceptanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        path = self.base / '.agenticops'
        path.mkdir()
        self.product = tapdata_source(self.base)
        (path / 'station.json').write_text(json.dumps({'product_root': str(self.product), 'project': 'tapdata'}))
        initialize_station(self.base)
        task_store.initialize_current(self.base)

    def packet(self, kind='10010'):
        items = [criterion('behavior', 'behavior'), criterion('regression', 'regression')]
        return {'jira': issue_snapshot(self.base, kind=kind), 'repositories': [code_candidate()],
                'scope': {'intent': '验证指定用户行为', 'customer_impact': '限定范围见验收材料',
                          'source_ref': 'fixture:issue', 'delivery_targets': [TARGET],
                          'output': {'kind': 'code'}, 'criteria': items},
                'observations': [observation(case) for case in items]}

    def check(self, packet):
        return acceptance_checklist.external(self.base, ISSUE, packet)

    def test_intake_reports_current_form_and_early_jira_test_requirement_without_a_run(self):
        snapshot = issue_snapshot(self.base, kind='10011')
        fields = snapshot['issue']['fields']
        fields.update(status={'name': '正在进行'}, labels=['T3'], customfield_10092=None)
        snapshot['transitions'] = [
            {'id': '111', 'to': {'name': 'Tests Passed'}, 'fields': {
                'customfield_10092': {'name': 'Issue Analysis', 'required': True, 'schema': {'type': 'string'}}}},
            {'id': '555', 'to': {'name': 'Canceled'}, 'fields': {
                'resolution': {'name': 'Resolution', 'required': True, 'schema': {'type': 'option'}}}},
        ]
        before = task_store.current_path(self.base).read_bytes()
        report = jira_status.intake_check(self.base, ISSUE, snapshot)
        self.assertEqual(report['current_status'], '正在进行')
        action, = report['current_actions']
        self.assertEqual((action['trigger'], action['transition_id'], action['form_observed']), ('tests_passed', '111', True))
        self.assertIn('customfield_10092', action['pending_fields'])
        self.assertEqual(report['fields']['customfield_10092']['state'], 'empty')
        self.assertIn('customfield_10092', report['pending'])
        self.assertNotIn('resolution', report['fields'])
        self.assertEqual(report['tests_passed_test_requirement']['outcome'], 'missing')
        self.assertEqual(task_store.current_path(self.base).read_bytes(), before)
        self.assertIsNone(task_store.read_task(self.base))

        fields.update(status={'name': 'Tests Passed'}, labels=[], fixVersions=[])
        snapshot['transitions'] = [{'id': '131', 'to': {'name': 'Pull Request Submitted'}, 'fields': {}}]
        report = jira_status.intake_check(self.base, ISSUE, snapshot)
        action, = report['current_actions']
        self.assertEqual(action['trigger'], 'pr_submitted')
        self.assertEqual(report['fields']['customfield_10372']['state'], 'unread')
        self.assertIn('customfield_10372', action['pending_fields'])
        self.assertIn('fixVersions', action['pending_fields'])

    def test_external_draft_adopts_existing_reports_without_worktree_or_run(self):
        packet = self.packet()
        jira = packet['jira']
        jira['issue']['fields']['status'] = {'id': '50', 'name': 'Analyzed'}
        jira['issue']['fields']['assignee']['displayName'] = 'Fixture Assignee'
        state = task_store.current_path(self.base).read_bytes()
        report = self.check(packet)
        handoff = report['handoff']
        self.assertEqual(handoff['jira'], {'status': 'Analyzed', 'assignee_display_name': 'Fixture Assignee',
            'source_ref': jira['source_ref'], 'observed_at': None,
            'field_updated_at': jira['issue']['fields']['updated']})
        self.assertIsNone(handoff['local_run'])
        rules = quality.config(self.base, report)
        self.assertEqual(handoff['evaluation_rules'], {'contract_revision': rules['contract_revision'], 'digest': quality.digest(rules)})
        self.assertEqual(report['repositories'][TARGET]['work_branch'], 'engineer/hotfix/verify-widget.7')
        self.assertEqual([row['status'] for row in report['checks'] if row['id'].startswith('case:')], ['reusable'] * 2)
        self.assertNotIn(TARGET + ':merge', report['actions']['acceptance']['blocking'])
        self.assertNotIn('jira:tests_passed:linked_test', report['actions']['acceptance']['blocking'])
        self.assertIn('jira:tests_passed:linked_test', report['actions']['tests_passed']['blocking'])
        self.assertIn('jira:tests_passed:field:0', report['actions']['tests_passed']['blocking'])
        self.assertNotIn('jira:tests_passed:field:0', report['actions']['pr_ready']['blocking'])
        self.assertIn(TARGET + ':merge', report['actions']['delivery']['blocking'])
        self.assertEqual(task_store.current_path(self.base).read_bytes(), state)
        self.assertIsNone(task_store.read_task(self.base))

    def test_managed_handoff_reports_local_facts_without_inventing_unread_jira(self):
        task = {'issue_key': ISSUE, 'run_id': 'run-handoff-fixture', 'task_class': 'defect_fix',
                'stage': 'implementation', 'facts': {'agenticops_version': 'fixture-takeover-version'},
                'history': [], 'pending': {}, 'repositories': []}
        save_task(self.base, task, ownership=False)
        current = task_store.read_task(self.base, ISSUE)
        before = task_store.current_path(self.base).read_bytes()
        report = acceptance_checklist.managed(self.base, current)
        self.assertIsNone(report['handoff']['jira'])
        self.assertEqual(report['handoff']['local_run'], {'run_id': task['run_id'], 'stage': 'implementation',
                                                         'takeover_version': 'fixture-takeover-version'})
        rules = quality.config(self.base, current)
        self.assertEqual(report['handoff']['evaluation_rules'], {'contract_revision': rules['contract_revision'],
                                                                  'digest': quality.digest(rules)})
        jira = issue_snapshot(self.base, kind='10011')
        jira['issue']['fields']['status'] = {'id': '50', 'name': 'Tests Passed'}
        reread = acceptance_checklist.managed(self.base, current, jira)['handoff']
        self.assertEqual(reread['jira']['status'], 'Tests Passed')
        self.assertIsNone(reread['jira']['assignee_display_name'])
        self.assertEqual(reread['local_run'], report['handoff']['local_run'])
        self.assertEqual(task_store.current_path(self.base).read_bytes(), before)

    def test_general_code_routes_status_policy_by_real_jira_type(self):
        packet = self.packet('10008')
        self.assertEqual(self.check(packet)['task_class'], 'general_task')

    def test_missing_execution_and_changed_head_are_distinct_and_backfill_independent(self):
        packet = self.packet()
        packet['jira']['observed_at'] = time_ago()
        packet['observations'].pop()
        packet['repositories'][0]['head_sha'] = 'e' * 40
        report = self.check(packet)
        self.assertEqual(report['handoff']['jira']['observed_at'], packet['jira']['observed_at'])
        checks = {row['id']: row for row in report['checks']}
        self.assertEqual(checks['case:behavior']['status'], 'STALE')
        self.assertEqual(checks['case:regression']['status'], 'NOT_RUN')
        blockers = report['actions']['acceptance']['blocking']
        self.assertIn('case:behavior', blockers)
        self.assertIn('case:regression', blockers)
        self.assertEqual(report['jira_backfill'], 'independent')
        ready = jira_backfill.plan(self.base, ISSUE, self.backfill_packet())
        self.assertIn(FIELD, ready['request']['fields'])

    def test_independent_case_survives_unrelated_head_and_report_reread(self):
        packet = self.packet()
        independent = packet['scope']['criteria'][0]
        independent.update(dependency_targets=[], dependency_scope_ref='fixture:unit imports only its local module')
        other = code_candidate()
        other['repository'] = 'tapdata/tapdata-connectors'
        other['head_sha'] = 'c' * 40
        extra_target = other['repository'] + '@develop'
        packet['repositories'].append(other)
        packet['scope']['delivery_targets'].append(extra_target)
        first = self.check(packet)
        packet['observations'][0]['execution']['observed_at'] = time_ago(1)
        repeated = self.check(packet)
        self.assertEqual(first['acceptance_digest'], repeated['acceptance_digest'])
        other['head_sha'] = 'd' * 40
        report = self.check(packet)
        self.assertEqual(next(r['status'] for r in report['checks'] if r['id'] == 'case:behavior'), 'reusable')
        self.assertEqual(next(r['status'] for r in report['checks'] if r['id'] == 'case:regression'), 'STALE')

    def test_same_tree_merge_can_reuse_report_but_failed_check_still_blocks_ready(self):
        packet = self.packet()
        pr = packet['repositories'][0]['pr']
        pr.update(state='MERGED', draft=False, merge_sha='f' * 40, head_tree=TREE, merge_tree=TREE,
                  review={'state': 'APPROVED', 'head_sha': SHA, 'source_ref': 'fixture:review'}, tree_source_ref='fixture:git/tree')
        packet['observations'][0]['execution']['target_revision'] = pr['merge_sha']
        pr['checks']['state'] = 'FAILURE'
        report = self.check(packet)
        self.assertEqual(next(r['status'] for r in report['checks'] if r['id'] == 'case:behavior'), 'reusable')
        self.assertFalse(report['actions']['pr_ready']['applicable'])
        self.assertIn(TARGET + ':ci', report['actions']['delivery']['blocking'])
        self.assertNotIn(TARGET + ':ci', report['actions']['acceptance']['blocking'])
        pr['merge_tree'] = 'd' * 40
        report = self.check(packet)
        self.assertIn('delivery_case:regression', report['actions']['delivery']['blocking'])
        self.assertNotIn('delivery_case:behavior', report['actions']['delivery']['blocking'])
        self.assertEqual(next(r['status'] for r in report['checks'] if r['id'] == 'case:behavior'), 'reusable')

    def test_same_checkout_ci_and_a_stale_pr_summary(self):
        packet = self.packet()
        row = packet['repositories'][0]
        row['pr']['verification_summary']['head_sha'] = 'f' * 40
        case = packet['scope']['criteria'][0]
        report = observation(case, origin='ci')
        report['ci'] = {'run_ref': 'fixture:run/1', 'attempt': 1, 'checkout_sha': SHA, 'head_sha': SHA}
        packet['observations'][0] = report
        result = self.check(packet)
        self.assertIn(TARGET + ':summary', result['actions']['pr_ready']['blocking'])
        self.assertEqual(next(r['status'] for r in result['checks'] if r['id'] == 'case:behavior'), 'reusable')

    def test_ci_reproduction_cannot_checkout_the_repaired_head(self):
        packet = self.packet('10011')
        case = criterion('reproduction', 'reproduction')
        packet['scope']['criteria'] = [case]
        report = observation(case, BASE, origin='ci', raw='FAIL')
        report['ci'] = {'run_ref': 'fixture:run/1', 'attempt': 1, 'checkout_sha': SHA, 'head_sha': BASE,
                        'tested_tree': TREE, 'checkout_ref': 'fixture:checkout'}
        packet['observations'] = [report]
        result = self.check(packet)
        self.assertEqual(next(r['status'] for r in result['checks'] if r['id'] == 'case:reproduction'), 'UNKNOWN')
        self.assertIn('case:reproduction', result['actions']['acceptance']['blocking'])

    def verified_defect_packet(self):
        packet = self.packet('10011')
        criteria = [criterion('original-scenario', 'reproduction'), criterion('fixed-scenario', 'fix'),
                    criterion('regression-scenario', 'regression')]
        for case in criteria:
            case['verification_scope'] = 'confirmed scope'
        packet['scope']['criteria'] = criteria
        packet['observations'] = [observation(criteria[0], BASE, raw='FAIL'),
                                  *[observation(case) for case in criteria[1:]]]
        row = {'repository': REPO, 'scope': 'confirmed scope', 'level': 'L1', 'knowledge_ref': 'fixture:knowledge',
               'rationale': 'required', 'case_strategy': 'reuse', 'execution_plan': 'checked', 'framework_supported': True,
               'framework_ref': 'fixture:framework',
               'cases': [{'id': 'case', 'change': 'reuse', 'reason': 'previous', 'baseline_ref': 'fixture:baseline'}]}
        packet['scope']['verification_facts'] = {TARGET: {'fix_plan': {'integration_tests': [row]}}}
        report = {'repository': REPO, 'target_revision': SHA, 'source_ref': 'fixture:pr', 'analysis_ref': 'fixture:analysis',
                  'case_review_ref': 'fixture:case_review', 'case_version': 'v1',
                  'dependency_analysis_ref': 'fixture:depanalysis', 'required_scope': ['confirmed scope'],
                  'results': [{'scope': 'confirmed scope', 'level': 'L1', 'method': 'integration', 'result': 'PASS',
                               'report_ref': 'fixture:it', 'tests': 1, 'failures': 0, 'errors': 0, 'skipped': 0,
                               'case_coverage': {'status': 'covered', 'reason': 'reused', 'framework_supported': True,
                                                 'cases': [{'id': 'case', 'status': 'written', 'result': 'PASS',
                                                            'case_ref': 'fixture:casev1', 'report_ref': 'fixture:actual'}]}}]}
        packet['verification'] = {TARGET: {'ci': dict(report, kind='ci', head_revision=SHA, run_ref='fixture:ci:1', attempt=1,
                                                     checkout_ref='fixture:checkout', checkout_sha=SHA),
                                           'local': dict(report, kind='local')}}
        first = self.check(packet)
        packet['scope_confirmation'] = confirmation(first['scope_digest'])
        packet['acceptance_confirmation'] = confirmation(first['acceptance_digest'])
        return packet

    def test_complete_local_and_ci_reuse_existing_sufficient_it_policy(self):
        packet = self.verified_defect_packet()
        final = self.check(packet)
        for action in ('acceptance', 'tests_passed', 'pr_ready'):
            self.assertEqual(final['actions'][action]['blocking'], [])
        jira_fields = packet['jira']['issue']['fields']
        jira_fields['labels'] = ['T3']
        t3 = self.check(packet)
        self.assertEqual(t3['actions']['acceptance']['blocking'], [])
        self.assertEqual(t3['actions']['tests_passed']['blocking'], ['jira:tests_passed:linked_test'])
        jira_fields.update(priority={'name': 'Medium'}, customfield_10097={'value': 'No'},
                           customfield_10416={'value': 'Exception Approved - Low Risk'},
                           customfield_10417='已审批的低风险说明')
        self.assertEqual(self.check(packet)['actions']['tests_passed']['blocking'], [])
        jira_fields['priority']['name'] = 'High'
        self.assertIn('jira:tests_passed:linked_test', self.check(packet)['actions']['tests_passed']['blocking'])
        jira_fields['labels'] = []
        self.assertEqual(final['actions']['delivery']['blocking'], [TARGET + ':merge'])
        merge = 'e' * 40
        pr = packet['repositories'][0]['pr']
        pr.update(state='MERGED', draft=False, merge_sha=merge, merge_tree=TREE, head_tree=TREE,
                  tree_source_ref='fixture:tree', review={'head_sha': SHA, 'state': 'APPROVED', 'source_ref': 'fixture:review'})
        for material in packet['verification'][TARGET].values():
            material['target_revision'] = merge
        packet['verification'][TARGET]['ci'].update(head_revision=merge, checkout_sha=merge)
        for item in packet['observations'][1:]:
            item['execution']['target_revision'] = merge
        first = self.check(packet)
        packet['acceptance_confirmation'] = confirmation(first['acceptance_digest'])
        self.assertEqual(self.check(packet)['actions']['delivery']['blocking'], [])
        packet['verification'][TARGET].pop('local')
        result = self.check(packet)
        self.assertTrue(any(key.startswith('linked_tests:') for key in result['actions']['tests_passed']['blocking']))

    def merged_packet(self):
        packet = self.verified_defect_packet()
        pr = packet['repositories'][0]['pr']
        pr.update(state='MERGED', draft=False, merge_sha='f' * 40, head_tree=TREE, merge_tree=TREE,
                  merged_at=time_ago(100), tree_source_ref='fixture:tree',
                  review={'state': 'APPROVED', 'head_sha': SHA, 'source_ref': 'fixture:review'})
        snapshot = packet['jira']
        snapshot['transitions'] = [{'id': '291', 'to': {'id': '10055', 'name': 'Merged'}, 'fields': {}}]
        snapshot['issue']['fields'].update(status={'id': '10008', 'name': 'Pull Request Submitted'},
            versions=[{'id': '10932', 'name': 'develop'}], fixVersions=[],
            customfield_10370={'id': '11', 'value': 'Product Defect'},
            customfield_10371={'id': '12', 'value': 'Implementation Defect'},
            customfield_10098={'id': '13', 'value': 'TM'},
            customfield_10097={'id': '14', 'value': 'Yes'},
            customfield_10111=[{'accountId': 'fixture-user'}], customfield_10372=pr['url'])
        def paragraph(value):
            return {'type': 'doc', 'version': 1, 'content': [
                {'type': 'paragraph', 'content': [{'type': 'text', 'text': value}]}]}
        snapshot['issue']['fields'].update(customfield_10092=paragraph('修复前复现与原因'),
                                          customfield_10093=paragraph('修复、测试证据和客户影响'))
        snapshot['field_metadata'] = {
            'customfield_10371': {'name': 'Root Cause Category', 'schema': {'type': 'option'}},
            'customfield_10097': {'name': 'Test can be automated', 'schema': {'type': 'option'}},
            'customfield_10111': {'name': 'Tester', 'schema': {'type': 'array'}},
            'customfield_10093': {'name': 'Fix Details', 'operations': ['set'], 'schema': {
                'type': 'string', 'custom': 'com.atlassian.jira.plugin.system.customfieldtypes:textarea'}},
            'customfield_10372': {'name': 'Original PR URL', 'operations': ['set'], 'schema': {'type': 'string'}},
        }
        document = {'snapshot': snapshot, 'acceptance': packet, 'release_impact': {
            'coverage': '已逐项核对使用中的发行版本和 develop 的触发路径',
            'source_ref': 'fixture:release-impact', 'decision': 'no_backport', 'disposition': '没有需要回补的发布线',
            'basis': [{'kind': 'release_ref', 'ref': 'v4.25.0', 'revision': BASE, 'source_ref': 'fixture:git/release'}],
            'affected_version_ids': ['10932'], 'unresolved': [], 'required_targets': []}}
        self.confirm_release_impact(document)
        return document

    def confirm_release_impact(self, packet):
        impact = jira_merged.plan(self.base, ISSUE, packet)['release_impact']
        packet['release_impact']['confirmation'] = confirmation(impact['digest'])

    def approve_merge_plan(self, packet):
        self.confirm_release_impact(packet)
        plan = jira_merged.plan(self.base, ISSUE, packet)
        self.assertEqual(plan['blockers'], [], plan)
        self.assertEqual(plan['missing_fields'], [], plan)
        self.assertEqual(plan['status'], 'ready')
        packet.update(operation_id='op-merged-90001', plan_digest=plan['digest'],
                      authorization=confirmation(plan['digest']))
        return plan

    def test_cold_merged_acceptance_transitions_once_and_recovers_lost_response(self):
        packet = self.merged_packet()
        plan = self.approve_merge_plan(packet)
        self.assertEqual(plan['transition_trigger'], 'merged')
        self.assertFalse(plan['acceptance']['actions']['pr_ready']['applicable'])
        ready = jira_backfill.prepare(self.base, ISSUE, packet, kind='merged')
        self.assertEqual(ready['native_request']['transition'], {'id': '291'})
        self.assertIsNone(jira_backfill.prepare(self.base, ISSUE, packet, kind='merged')['native_request'])
        self.assertIsNone(task_store.read_task(self.base))
        with self.assertRaisesRegex(ValueError, 'merged-readback'):
            jira_backfill.clear(self.base)
        with self.assertRaisesRegex(ValueError, '原 Jira 写入类型'):
            jira_backfill.readback(self.base, ISSUE, packet)
        with self.assertRaisesRegex(ValueError, '禁止盲目重发'):
            jira_backfill.readback(self.base, ISSUE, packet, kind='merged')
        fields = packet['snapshot']['issue']['fields']
        fields.update(status={'id': '10055', 'name': 'Merged'}, updated=time_ago())
        self.assertEqual(jira_backfill.readback(self.base, ISSUE, packet, kind='merged')['status'], 'verified')
        self.assertEqual(jira_backfill.readback(self.base, ISSUE, packet, kind='merged')['status'], 'verified')
        self.assertEqual(jira_merged.plan(self.base, ISSUE, packet)['status'], 'already_merged')
        self.assertEqual(execution.status(self.base)['status'], 'unclaimed')
        self.assertIsNotNone(jira_backfill.rollback_problem(self.base, merged_only=True))
        jira_backfill.clear(self.base)
        self.assertIsNone(jira_backfill.rollback_problem(self.base, merged_only=True))

    def test_cold_merge_uses_live_upstream_form_and_never_guesses_direct_transition(self):
        packet = self.merged_packet()
        del packet['release_impact']
        snapshot = packet['snapshot']
        snapshot['issue']['fields']['status'] = {'id': '3', 'name': '正在进行'}
        snapshot['transitions'] = [
            {'id': '111', 'to': {'id': '10082', 'name': 'Tests Passed'}, 'fields': {
                'customfield_13000': {'name': 'Native required field', 'required': True, 'schema': {'type': 'string'}}}},
            {'id': '291', 'to': {'id': '10055', 'name': 'Merged'}, 'fields': {}}]
        snapshot['field_metadata']['reporter'] = {'name': 'Reporter', 'required': True, 'schema': {'type': 'user'}}
        plan = jira_merged.plan(self.base, ISSUE, packet)
        self.assertEqual(plan['transition_trigger'], 'tests_passed')
        self.assertEqual(plan['missing_fields'], ['customfield_13000'])
        self.assertEqual(plan['field_guidance'][0]['state'], 'unread')
        self.assertIsNone(plan['request'])
        snapshot['issue']['fields']['customfield_13000'] = 'has native value'
        plan = jira_merged.plan(self.base, ISSUE, packet)
        self.assertEqual(plan['release_impact']['status'], 'missing')
        self.assertEqual(plan['request']['transition'], {'id': '111'})
        snapshot['transitions'][0]['fields'] = ['unread form']
        plan = jira_merged.plan(self.base, ISSUE, packet)
        self.assertTrue(plan['blockers'])
        self.assertIsNone(plan['request'])
        snapshot['issue']['fields']['status'] = {'id': '40', 'name': 'Analyzed'}
        snapshot['transitions'] = [{'id': '421', 'to': {'id': '3', 'name': '正在进行'}, 'fields': {}}]
        plan = jira_merged.plan(self.base, ISSUE, packet)
        self.assertEqual(plan['request']['transition'], {'id': '421'})
        self.assertIsNone(task_store.read_task(self.base))

    def test_managed_merge_surfaces_local_delivery_blockers_before_jira_writes(self):
        packet = self.merged_packet()
        current = {'issue_key': ISSUE, 'run_id': ISSUE + '-12345678', 'stage': 'ci_validation',
                   'facts': {}, 'outcome': 'in_progress'}
        with mock.patch.object(station, 'evaluate_completion', return_value={
                'ready': False, 'proof': None, 'problems': ['审查意见尚未处置']}) as evaluate:
            plan = jira_merged.plan(self.base, ISSUE, packet, current)
            evaluate.assert_called_once_with(self.base, current)
        self.assertEqual(plan['blockers'], ['审查意见尚未处置'])
        self.assertEqual(plan['local_completion']['next_action'], 'resolve_delivery_blockers')
        self.assertEqual(plan['acceptance']['handoff']['local_run']['run_id'], current['run_id'])
        self.assertIsNone(plan['request'])
        self.assertIn(FIELD, jira_backfill.plan(self.base, ISSUE, self.backfill_packet())['request']['fields'])

        proof = {'deliveries': [{'pr': 76}]}
        with mock.patch.object(station, 'evaluate_completion', return_value={
                'ready': True, 'proof': proof, 'problems': []}):
            plan = jira_merged.plan(self.base, ISSUE, packet, current)
            self.assertEqual(plan['request']['transition'], {'id': '291'})
            packet['snapshot']['issue']['fields']['status'] = {'id': '10055', 'name': 'Merged'}
            plan = jira_merged.plan(self.base, ISSUE, packet, current)
        self.assertEqual(plan['status'], 'already_merged')
        self.assertEqual(plan['local_completion']['next_action'], 'advance_completed')
        self.assertIsNone(plan['request'])

    def test_jira_progress_reuses_verified_merge_receipt_for_exact_run_and_delivery(self):
        packet = self.merged_packet()
        plan = jira_merged.plan(self.base, ISSUE, packet)
        marker = jira_watermark.config(self.base)['marker_fields']
        run_id = ISSUE + '-12345678'
        plan['conditions']['ownership_fields'][marker['run_id']] = {'value': run_id}
        plan['conditions']['ownership_fields'][marker['station']] = {
            'value': station_context.read_binding(self.base)['station_id']}
        record = {'operation_id': 'op-verified-merge-test', 'kind': 'merged', 'transition_trigger': 'merged',
                  'request': plan['request'], 'request_digest': quality.digest(plan['request']),
                  'conditions': plan['conditions'], 'deliveries': plan['deliveries']}
        record['record_digest'] = quality.digest(record)
        record.update(status='intent', readback_ref='fixture:jira/merged')
        ledger = {'schema_version': 1, 'operations': {record['operation_id']: record}}
        path = jira_backfill.state_path(self.base)
        path.write_text(json.dumps(ledger))
        current = {'issue_key': ISSUE, 'run_id': run_id, 'task_class': 'defect_fix',
                   'facts': {'jira_routing': {'issue_id': '90001', 'issue_type_id': '10011', 'task_class': 'defect_fix'}},
                   'task_repositories': {REPO: {'deliveries': [
                       {'repository': REPO, 'pr': 76, 'pr_head': SHA, 'merge_commit': 'f' * 40}]}},
                   'stage': 'completed'}
        save_task(self.base, dict(current, stage='ci_validation', task_repositories={}, repositories=[],
                                  history=[], pending=None), ownership=False)
        self.assertNotIn('merged', jira_status.observed_attempts(self.base, current))
        record['status'] = 'verified'
        path.write_text(json.dumps(ledger))
        before = path.read_bytes()
        self.assertEqual(jira_status.observed_attempts(self.base, current)['merged']['readback_status'], 'Merged')
        current['outcome'] = 'completed'
        packet['snapshot']['issue']['fields']['status'] = {'id': '10055', 'name': 'Merged'}
        read_only = jira_merged.plan(self.base, ISSUE, {'snapshot': packet['snapshot']}, current)
        self.assertEqual(read_only['status'], 'already_merged')
        self.assertEqual(read_only['blockers'], [])
        self.assertEqual(read_only['release_impact']['status'], 'missing')
        self.assertEqual(read_only['local_completion']['status'], 'completed')
        self.assertIsNone(read_only['request'])
        self.assertEqual(path.read_bytes(), before)
        self.assertNotIn('merged', jira_status.load_state(self.base, current)['attempts'])
        self.assertNotIn('merged', jira_status.observed_attempts(self.base, dict(current, run_id=ISSUE + '-87654321')))
        current['task_repositories'][REPO]['deliveries'][0]['merge_commit'] = 'e' * 40
        self.assertNotIn('merged', jira_status.observed_attempts(self.base, current))

    def test_develop_merge_cannot_settle_unassessed_release_impact(self):
        packet = self.merged_packet()
        assessment = packet.pop('release_impact')
        plan = jira_merged.plan(self.base, ISSUE, packet)
        self.assertEqual(plan['release_impact']['status'], 'missing')
        self.assertEqual(plan['blockers'], plan['release_impact']['blockers'])
        self.assertIsNone(plan['request'])
        self.assertEqual(plan['acceptance']['actions']['delivery']['blocking'], [])
        self.assertIn(FIELD, jira_backfill.plan(self.base, ISSUE, self.backfill_packet())['request']['fields'])

        packet['release_impact'] = dict(assessment, basis=[{'kind': 'release_ref', 'ref': 'refs/heads/develop',
            'revision': BASE, 'source_ref': 'fixture:git/develop'}])
        invalid = jira_merged.plan(self.base, ISSUE, packet)
        self.assertIn('缺少可核验的发布范围依据', invalid['blockers'][0])
        self.assertIsNone(invalid['request'])
        packet['release_impact'] = assessment
        self.assertEqual(jira_merged.plan(self.base, ISSUE, packet)['status'], 'ready')
        assessment['decision'] = 'pending'
        self.confirm_release_impact(packet)
        self.assertIsNone(jira_merged.plan(self.base, ISSUE, packet)['request'])
        assessment.update(unresolved=['当前维护线仍待核对'], required_targets=[REPO + '@release-v4.25.0'],
                          affected_version_ids=['10932', '11003'], decision='backport')
        self.confirm_release_impact(packet)
        blocked = jira_merged.plan(self.base, ISSUE, packet)
        self.assertIn('versions', blocked['missing_fields'])
        self.assertIn('发布线影响尚待确认：当前维护线仍待核对', blocked['blockers'])
        self.assertIn('必修发布交付尚未核实合并：' + REPO + '@release-v4.25.0', blocked['blockers'])
        self.assertEqual(plan['acceptance_digest'], blocked['acceptance_digest'])
        self.assertIsNone(blocked['request'])

    def test_active_run_already_merged_still_surfaces_release_gap_in_completion(self):
        packet = self.merged_packet()
        del packet['release_impact']
        packet['snapshot']['issue']['fields']['status'] = {'id': '10055', 'name': 'Merged'}
        current = {'issue_key': ISSUE, 'run_id': ISSUE + '-12345678', 'stage': 'ci_validation',
                   'facts': {}, 'outcome': 'in_progress'}
        with mock.patch.object(jira_status, 'delivery_ready', return_value=(True, [])):
            plan = jira_merged.plan(self.base, ISSUE, packet, current)
        self.assertEqual(plan['status'], 'already_merged')
        self.assertEqual(plan['local_completion']['status'], 'blocked')
        self.assertEqual(plan['local_completion']['blocking'], plan['release_impact']['blockers'])
        self.assertIsNone(plan['request'])

    def test_merge_checks_all_required_prs_even_in_same_repo_and_allows_backfill(self):
        packet = self.merged_packet()
        acceptance = packet['acceptance']
        primary = acceptance['repositories'][0]
        other = copy.deepcopy(primary)
        target = TARGET + '#77'
        other.update(work_branch='engineer/independent-fix', delivery_target=target)
        other['pr'].update(number=77, url='https://github.com/' + REPO + '/pull/77',
                           head_ref=other['work_branch'], state='OPEN')
        acceptance['repositories'].append(other)
        acceptance['scope']['delivery_targets'].append(target)
        acceptance['scope']['verification_facts'][target] = copy.deepcopy(acceptance['scope']['verification_facts'][TARGET])
        verification = acceptance['verification']
        verification[target] = copy.deepcopy(verification[TARGET])
        for left, right in ((TARGET, target), (target, TARGET)):
            for material in verification[left].values():
                material['dependency_revisions'] = {right: SHA}
        scope_criteria = copy.deepcopy(acceptance['scope']['criteria'])
        for case, execution in zip(scope_criteria, copy.deepcopy(acceptance['observations'])):
            case.update(id=case['id'] + '-other', target=target)
            execution['criterion_id'] = case['id']
            acceptance['scope']['criteria'].append(case)
            acceptance['observations'].append(execution)
        for execution in acceptance['observations']:
            execution['execution']['dependency_revisions'] = {
                TARGET if execution['criterion_id'].endswith('-other') else target: SHA}
        report = self.check(acceptance)
        acceptance['scope_confirmation'] = confirmation(report['scope_digest'])
        acceptance['acceptance_confirmation'] = confirmation(report['acceptance_digest'])
        fields = packet['snapshot']['issue']['fields']
        fields['customfield_10093'] = None
        blocked = jira_merged.plan(self.base, ISSUE, packet)
        self.assertIn(target + ':merge', blocked['blockers'])
        self.assertIn('customfield_10093', blocked['missing_fields'])
        self.assertIsNone(blocked['request'])
        backfill = {'snapshot': packet['snapshot'], 'facts': {
            'test_evidence': [{'text': '已核实证据，另一项等待合并', 'source_ref': 'fixture:reports'}]}}
        self.assertIn('customfield_10093', jira_backfill.plan(self.base, ISSUE, backfill)['request']['fields'])
        backfill_intent = self.prepare(backfill)
        fields.update(backfill_intent['native_request']['fields'], updated=time_ago())
        self.assertEqual(jira_backfill.readback(self.base, ISSUE, backfill)['status'], 'verified')
        self.assertIn(target + ':merge', jira_merged.plan(self.base, ISSUE, packet)['blockers'])
        other['pr']['state'] = 'MERGED'
        report = self.check(acceptance)
        acceptance['acceptance_confirmation'] = confirmation(report['acceptance_digest'])
        plan = self.approve_merge_plan(packet)
        self.assertEqual([row['number'] for row in plan['deliveries']], [76, 77])
        other['pr']['merged_at'] = None
        self.assertIn(target + ':merged_readback', jira_merged.plan(self.base, ISSUE, packet)['blockers'])

    def merged_release_packet(self):
        packet = self.merged_packet()
        acceptance, snapshot = packet['acceptance'], packet['snapshot']
        branch = 'release/4.0'
        target = REPO + '@' + branch
        acceptance['repositories'][0]['base_branch'] = branch
        acceptance['repositories'][0]['pr']['base_ref'] = branch
        acceptance['scope']['delivery_targets'] = [target]
        acceptance['scope']['verification_facts'][target] = acceptance['scope']['verification_facts'].pop(TARGET)
        acceptance['verification'][target] = acceptance['verification'].pop(TARGET)
        for case in acceptance['scope']['criteria']:
            case['target'] = target
        fields = snapshot['issue']['fields']
        fields['fixVersions'] = [{'id': '201', 'name': '先前版本'}]
        packet['release_impact'].update(required_targets=[target], decision='backport', disposition='回补 release/4.0')
        self.confirm_release_impact(packet)
        return packet, branch, target

    def test_merged_release_requires_the_confirmed_versions_in_jira(self):
        packet, branch, _ = self.merged_release_packet()
        acceptance = packet['acceptance']
        fields = packet['snapshot']['issue']['fields']
        plan = jira_merged.plan(self.base, ISSUE, packet)
        self.assertIn('待确认已合并修复线对应的 Jira Fix Version：' + branch, plan['blockers'])
        acceptance['scope']['delivery_versions'] = {
            branch: {'fix_version_ids': ['202'], 'source_ref': 'fixture:release-plan'}}
        report = self.check(acceptance)
        acceptance['scope_confirmation'] = confirmation(report['scope_digest'])
        acceptance['acceptance_confirmation'] = confirmation(report['acceptance_digest'])
        plan = jira_merged.plan(self.base, ISSUE, packet)
        self.assertEqual(plan['missing_fields'], ['fixVersions'])
        fields['fixVersions'].append({'id': '202', 'name': '实际修复版本'})
        self.approve_merge_plan(packet)

    def test_already_merged_does_not_offer_completion_while_release_ci_failed(self):
        packet, branch, target = self.merged_release_packet()
        acceptance = packet['acceptance']
        acceptance['scope']['delivery_versions'] = {
            branch: {'fix_version_ids': ['202'], 'source_ref': 'fixture:release-plan'}}
        packet['snapshot']['issue']['fields'].update(
            status={'id': '10055', 'name': 'Merged'}, fixVersions=[{'id': '202', 'name': '实际修复版本'}])
        acceptance['repositories'][0]['pr']['checks']['state'] = 'FAILURE'
        report = self.check(acceptance)
        acceptance['scope_confirmation'] = confirmation(report['scope_digest'])
        acceptance['acceptance_confirmation'] = confirmation(report['acceptance_digest'])
        current = {'issue_key': ISSUE, 'run_id': ISSUE + '-12345678', 'stage': 'ci_validation',
                   'facts': {}, 'outcome': 'in_progress'}
        with mock.patch.object(jira_status, 'delivery_ready', return_value=(True, [])):
            plan = jira_merged.plan(self.base, ISSUE, packet, current)
        self.assertEqual(plan['status'], 'already_merged')
        self.assertEqual(plan['release_impact']['status'], 'confirmed')
        self.assertEqual(plan['local_completion']['status'], 'blocked')
        self.assertIn(target + ':ci', plan['local_completion']['blocking'])

    def test_release_target_fix_version_is_only_due_at_settlement(self):
        packet, _, _ = self.merged_release_packet()
        acceptance, snapshot = packet['acceptance'], packet['snapshot']
        fields = snapshot['issue']['fields']
        fields['status'] = {'id': '3', 'name': '正在进行'}
        snapshot['transitions'] = [{'id': '111', 'to': {'id': '10082', 'name': 'Tests Passed'}, 'fields': {}}]
        report = self.check(acceptance)
        acceptance['scope_confirmation'] = confirmation(report['scope_digest'])
        acceptance['acceptance_confirmation'] = confirmation(report['acceptance_digest'])
        plan = jira_merged.plan(self.base, ISSUE, packet)
        self.assertEqual(plan['request']['transition'], {'id': '111'})
        self.assertNotIn('fixVersions', plan['missing_fields'])

    def test_merge_preserves_check_failure_and_requires_bound_skip_decision(self):
        packet = self.merged_packet()
        pr = packet['acceptance']['repositories'][0]['pr']
        pr['checks'].update(state='SKIPPED', count=2, jobs=[
            {'name': 'TM', 'conclusion': 'SUCCESS'}, {'name': 'Nightly', 'conclusion': 'SKIPPED'}])
        check = next(row for row in jira_merged.plan(self.base, ISSUE, packet)['acceptance']['checks']
                     if row['id'] == TARGET + ':ci')
        self.assertEqual(check['status'], 'blocked')
        pr['checks_confirmation'] = confirmation(check['digest'])
        self.approve_merge_plan(packet)
        pr['checks']['jobs'][1]['name'] = 'Added job'
        self.assertIn(TARGET + ':ci', jira_merged.plan(self.base, ISSUE, packet)['blockers'])
        pr['checks']['jobs'][1].update(name='Nightly', conclusion='FAILURE')
        self.assertIn(TARGET + ':ci', jira_merged.plan(self.base, ISSUE, packet)['blockers'])

    def test_external_defect_requires_product_delivery_without_restricting_other_tasks(self):
        tests = 'tapdata/t-layer3-test'
        packet = json.loads(json.dumps(self.merged_packet()).replace(REPO, tests))
        acceptance = packet['acceptance']
        report = self.check(acceptance)
        acceptance['scope_confirmation'] = confirmation(report['scope_digest'])
        acceptance['acceptance_confirmation'] = confirmation(report['acceptance_digest'])
        self.confirm_release_impact(packet)
        plan = jira_merged.plan(self.base, ISSUE, packet)
        self.assertEqual(['primary_delivery'], plan['blockers'])
        self.assertEqual(['customfield_10372'], plan['missing_fields'])
        self.assertIsNone(plan['request'])
        self.assertEqual([], plan['acceptance']['actions']['acceptance']['blocking'])
        for kind in ('10008', '10010'):
            other = json.loads(json.dumps(self.packet(kind)).replace(REPO, tests))
            self.assertNotIn('primary_delivery', self.check(other)['actions']['delivery']['blocking'])

    def test_product_and_test_delivery_requires_product_url_and_both_merges(self):
        packet = self.merged_packet()
        acceptance = packet['acceptance']
        tests = json.loads(json.dumps(acceptance).replace(REPO, 'tapdata/t-layer3-test'))
        target, = tests['scope']['delivery_targets']
        acceptance['repositories'].extend(tests['repositories'])
        acceptance['verification'].update(tests['verification'])
        acceptance['scope']['verification_facts'].update(tests['scope']['verification_facts'])
        acceptance['scope']['delivery_targets'].append(target)
        for case, result in zip(tests['scope']['criteria'], tests['observations']):
            case['id'] += '-test'
            result['criterion_id'] = case['id']
            acceptance['scope']['criteria'].append(case)
            acceptance['observations'].append(result)
        for name, reports in acceptance['verification'].items():
            for report in reports.values():
                report['dependency_revisions'] = {target if name == TARGET else TARGET: SHA}
        for result in acceptance['observations']:
            result['execution']['dependency_revisions'] = {TARGET if result['criterion_id'].endswith('-test') else target: SHA}
        report = self.check(acceptance)
        acceptance['scope_confirmation'] = confirmation(report['scope_digest'])
        acceptance['acceptance_confirmation'] = confirmation(report['acceptance_digest'])
        plan = self.approve_merge_plan(packet)
        self.assertEqual({TARGET, target}, {r['target'] for r in plan['deliveries']})
        test_pr = tests['repositories'][0]['pr']
        fields = packet['snapshot']['issue']['fields']
        fields['customfield_10372'] = test_pr['url']
        self.assertIn('customfield_10372', jira_merged.plan(self.base, ISSUE, packet)['missing_fields'])
        fields['customfield_10372'] = acceptance['repositories'][0]['pr']['url']
        test_pr['state'] = 'OPEN'
        self.assertIn(target + ':merge', jira_merged.plan(self.base, ISSUE, packet)['blockers'])

    def test_inconsistent_trees_for_one_commit_never_reuse_head_reports(self):
        packet = self.merged_packet()
        row = packet['acceptance']['repositories'][0]
        original = row['pr']
        other = 'e' * 40
        for change in ({'head_tree': other, 'merge_tree': other},
                       {'merge_sha': SHA, 'merge_tree': other},
                       {'merge_sha': SHA, 'head_tree': None, 'merge_tree': other}):
            with self.subTest(change=change):
                row['pr'] = dict(original, **change)
                plan = jira_merged.plan(self.base, ISSUE, packet)
                self.assertIn(TARGET + ':tree_conflict', plan['blockers'])
                self.assertIsNone(plan['request'])
                check = next(r for r in plan['acceptance']['checks'] if r['id'] == 'case:fixed-scenario')
                self.assertEqual('UNKNOWN', check['status'])
        row['pr'] = dict(original, merge_sha=SHA)
        self.approve_merge_plan(packet)

    def test_merged_version_can_reuse_pr_ci_and_prove_actual_merged_behavior_locally(self):
        packet = self.merged_packet()
        acceptance = packet['acceptance']
        pr = acceptance['repositories'][0]['pr']
        pr.pop('verification_summary')
        pr['merge_tree'] = 'e' * 40
        acceptance['verification'][TARGET]['local']['target_revision'] = pr['merge_sha']
        for observation in acceptance['observations'][1:]:
            observation['execution']['target_revision'] = pr['merge_sha']
        review = self.check(acceptance)
        acceptance['acceptance_confirmation'] = confirmation(review['acceptance_digest'])
        self.approve_merge_plan(packet)
        acceptance['verification'][TARGET]['local']['target_revision'] = SHA
        plan = jira_merged.plan(self.base, ISSUE, packet)
        self.assertIn(TARGET + ':merge_verification', plan['blockers'])
        self.assertIsNone(plan['request'])

    def test_merged_acceptance_reuses_a_report_with_additional_passing_cases(self):
        packet = self.merged_packet()
        acceptance = packet['acceptance']
        packet['snapshot']['linked_test_details'] = []
        reports = acceptance['verification'][TARGET]
        reports['local'] = copy.deepcopy(reports['local'])
        cases = reports['local']['results'][0]['case_coverage']['cases']
        cases.append(dict(cases[0], id='additional-mongo', report_ref='fixture:mongo-report'))
        report = self.check(acceptance)
        acceptance['acceptance_confirmation'] = confirmation(report['acceptance_digest'])
        self.approve_merge_plan(packet)
        cases.pop(0)
        report = self.check(acceptance)
        acceptance['acceptance_confirmation'] = confirmation(report['acceptance_digest'])
        self.assertIn('linked_tests:0', jira_merged.plan(self.base, ISSUE, packet)['blockers'])

    def test_merge_can_backfill_missing_structured_facts_without_overwriting(self):
        packet = self.merged_packet()
        snapshot = packet['snapshot']
        fields = snapshot['issue']['fields']
        url = fields.pop('customfield_10372')
        fields['customfield_10372'] = None
        self.assertIn('customfield_10372', jira_merged.plan(self.base, ISSUE, packet)['missing_fields'])
        backfill = {'snapshot': snapshot, 'values': {'original_pr_url': {'value': url, 'source_ref': 'fixture:pr'}}}
        result = self.prepare(backfill)
        self.assertEqual(result['native_request']['fields'], {'customfield_10372': url})
        fields.update(result['native_request']['fields'], updated=time_ago())
        self.assertEqual(jira_backfill.readback(self.base, ISSUE, backfill)['status'], 'verified')
        self.approve_merge_plan(packet)
        fields['customfield_10372'] = 'https://github.com/tapdata/tapdata-web/pull/99'
        plan = jira_backfill.plan(self.base, ISSUE, backfill)
        self.assertIn('original_pr_url', plan['unavailable'])
        self.assertEqual(plan['request']['fields'], {})
        self.assertIn('customfield_10372', jira_merged.plan(self.base, ISSUE, packet)['missing_fields'])

    def test_merged_t3_cannot_bypass_jira_test_after_tests_passed(self):
        packet = self.merged_packet()
        packet['snapshot']['issue']['fields']['labels'] = ['T3']
        plan = jira_merged.plan(self.base, ISSUE, packet)
        self.assertEqual(plan['transition_trigger'], 'merged')
        self.assertTrue(any('Jira Test' in reason for reason in plan['blockers']))
        self.assertIsNone(plan['request'])

    def test_merged_story_preserves_customer_acceptance(self):
        acceptance = self.packet()
        pr = acceptance['repositories'][0]['pr']
        pr.update(state='MERGED', draft=False, merge_sha='f' * 40, head_tree=TREE, merge_tree=TREE,
                  merged_at=time_ago(100), tree_source_ref='fixture:tree',
                  review={'state': 'APPROVED', 'head_sha': SHA, 'source_ref': 'fixture:review'})
        snapshot = acceptance['jira']
        snapshot['issue']['fields'].update(status={'id': '10008', 'name': 'Pull Request Submitted'},
                                          fixVersions=[{'id': '101', 'name': 'release'}], customfield_10414=None)
        snapshot['transitions'] = [{'id': '111', 'to': {'id': '10055', 'name': 'Merged'}, 'fields': {}}]
        plan = jira_merged.plan(self.base, ISSUE, {'snapshot': snapshot, 'acceptance': acceptance})
        self.assertEqual(plan['transition_trigger'], 'merged')
        self.assertIn('customfield_10414', plan['missing_fields'])
        self.assertIn('jira:customer_acceptance', plan['blockers'])
        self.assertIsNone(plan['request'])

    def test_independent_output_closes_without_a_synthetic_repository(self):
        packet = self.packet('10008')
        digest = 'f' * 64
        case = criterion('report', 'outcome', target=None, method='other')
        packet.update(repositories=[], observations=[observation(case, digest, origin='external', repository='artifact')])
        packet['scope'].update(output={'kind': 'independent_output', 'digest': digest, 'source_ref': 'fixture:file'},
                               delivery_targets=[], criteria=[case])
        report = self.check(packet)
        packet['scope_confirmation'] = confirmation(report['scope_digest'])
        packet['acceptance_confirmation'] = confirmation(report['acceptance_digest'])
        report = self.check(packet)
        self.assertEqual(report['actions']['delivery']['blocking'], [])
        self.assertFalse(report['actions']['pr_ready']['applicable'])
        packet['scope']['output']['digest'] = 'e' * 64
        self.assertIn('case:report', self.check(packet)['actions']['delivery']['blocking'])

    def backfill_packet(self):
        packet = {'snapshot': issue_snapshot(self.base), 'facts': {
            'fix_details': [{'text': '变更说明', 'source_ref': 'fixture:pr'}],
            'test_evidence': [{'text': '用例已运行，待研发确认', 'source_ref': 'fixture:raw-test'}],
            'customer_impact': [{'text': '已核实影响范围', 'source_ref': 'fixture:impact'}]}}
        snapshot = packet['snapshot']
        snapshot['field_metadata'] = {FIELD: {'operations': ['set'], 'schema': {'type': 'string',
            'custom': 'com.atlassian.jira.plugin.system.customfieldtypes:textarea'}}}
        snapshot['issue']['fields'][FIELD] = {'type': 'doc', 'version': 1, 'content': [
            {'type': 'paragraph', 'content': [{'type': 'text', 'text': '人工原文', 'marks': [{'type': 'strong'}]}]}]}
        return packet

    def prepare(self, packet):
        plan = jira_backfill.plan(self.base, ISSUE, packet)
        packet.update(plan_digest=plan['digest'], authorization=confirmation(plan['digest']), operation_id='op-jira-90001')
        return jira_backfill.prepare(self.base, ISSUE, packet)

    def test_jira_recovery_retains_rich_text_and_recovers_after_response_loss(self):
        packet = self.backfill_packet()
        original = copy.deepcopy(packet['snapshot']['issue']['fields'][FIELD])
        prepared = self.prepare(packet)
        result = prepared['native_request']['fields'][FIELD]
        self.assertEqual(result['content'][0], original['content'][0])
        self.assertIsNone(jira_backfill.prepare(self.base, ISSUE, packet)['native_request'])
        with self.assertRaisesRegex(ValueError, '先执行 backfill-readback'):
            jira_backfill.clear(self.base)
        with self.assertRaisesRegex(ValueError, '禁止盲目重发'):
            jira_backfill.readback(self.base, ISSUE, packet)
        packet['snapshot']['issue']['fields'][FIELD] = copy.deepcopy(result)
        packet['snapshot']['issue']['fields'][FIELD]['content'].append(original['content'][0])
        packet['snapshot']['issue']['fields']['updated'] = time_ago()
        self.assertEqual(jira_backfill.readback(self.base, ISSUE, packet)['status'], 'verified')
        self.assertEqual(jira_backfill.readback(self.base, ISSUE, packet)['status'], 'verified')
        jira_backfill.require_no_pending(self.base)
        self.assertEqual('unclaimed', execution.status(self.base)['status'])
        self.assertEqual(jira_backfill.plan(self.base, ISSUE, packet)['request']['fields'], {})
        self.assertIsNone(task_store.read_task(self.base))
        jira_backfill.clear(self.base)
        self.assertFalse(jira_backfill.state_path(self.base).exists())

    def test_jira_prepare_respects_current_execution_and_ownership_snapshot(self):
        packet = self.backfill_packet()
        with mock.patch.dict(os.environ, {execution.SESSION_ENV: 'e' * 32}):
            with task_store.task_state_lock(self.base, execution=False):
                execution.enter(self.base, coordination=False)
        with self.assertRaisesRegex(ValueError, '已有执行接管者'):
            self.prepare(packet)
        self.assertFalse(jira_backfill.state_path(self.base).exists())
        with mock.patch.dict(os.environ, {execution.SESSION_ENV: 'e' * 32}):
            with task_store.task_state_lock(self.base, execution=False):
                execution.release(self.base, execution.session_id())
        first = jira_backfill.plan(self.base, ISSUE, packet)
        packet['snapshot']['source_ref'] = 'fixture:jira/fresh-read'
        self.assertEqual(first['digest'], jira_backfill.plan(self.base, ISSUE, packet)['digest'])
        packet['snapshot']['issue']['fields']['customfield_10421'] = 'other owner'
        self.assertNotEqual(first['digest'], jira_backfill.plan(self.base, ISSUE, packet)['digest'])

    def test_settled_backfill_requires_fresh_snapshot_even_for_a_different_field(self):
        packet = self.assistance_packet()
        del packet['assistance']
        prepared = self.prepare(packet)
        stale = copy.deepcopy(packet)
        packet['snapshot']['issue']['fields'].update(prepared['native_request']['fields'], updated=time_ago())
        receipt = jira_backfill.readback(self.base, ISSUE, packet)
        self.assertEqual(dict(receipt, native_request=None), jira_backfill.prepare(self.base, ISSUE, stale))
        stale['operation_id'] = 'op-second-backfill'
        with self.assertRaisesRegex(ValueError, '刷新 Jira'):
            jira_backfill.prepare(self.base, ISSUE, stale)
        other = self.backfill_packet()
        snapshot = stale['snapshot']
        snapshot['field_metadata'].update(other['snapshot']['field_metadata'])
        snapshot['issue']['fields'][FIELD] = None
        stale.update(facts=other['facts'], values={})
        plan = jira_backfill.plan(self.base, ISSUE, stale)
        stale.update(plan_digest=plan['digest'], authorization=confirmation(plan['digest']))
        with self.assertRaisesRegex(ValueError, '刷新 Jira'):
            jira_backfill.prepare(self.base, ISSUE, stale)
        snapshot['issue']['fields'].update(packet['snapshot']['issue']['fields'])
        plan = jira_backfill.plan(self.base, ISSUE, stale)
        stale.update(plan_digest=plan['digest'], authorization=confirmation(plan['digest']))
        self.assertEqual({FIELD}, jira_backfill.prepare(self.base, ISSUE, stale)['native_request']['fields'].keys())

    def test_jira_backfill_while_current_run_waits_for_acceptance(self):
        task = {'issue_key': ISSUE, 'run_id': ISSUE + '-12345678', 'stage': 'pr_review',
                'task_class': 'defect_fix', 'repositories': [],
                'facts': {'jira_routing': {'issue_id': '123', 'issue_type_id': '10011', 'issue_type_name': 'Bug',
                                           'task_class': 'defect_fix', 'source_ref': 'fixture:issue'}},
                'history': [], 'pending': None}
        save_task(self.base, task)
        active = task_store.read_task(self.base, ISSUE)
        marker = jira_watermark.status(self.base, active)
        packet = self.backfill_packet()
        packet['snapshot']['issue']['id'] = marker['ownership']['issue_id']
        fields = packet['snapshot']['issue']['fields']
        with self.assertRaisesRegex(ValueError, 'Jira 类型或本地流程已变化'):
            self.prepare(packet)
        fields['issuetype'] = {'id': '10011', 'name': 'Bug'}
        fields.update(marker['expected_fields'], status={'name': '正在进行'})

        with mock.patch.object(jira_status, 'load_state', return_value={'attempts': {'takeover': {'outcome': 'unknown'}}}):
            with self.assertRaisesRegex(ValueError, '未确认的 Jira 状态转换'):
                self.prepare(packet)
        field = marker['marker_fields']['station']
        del fields[field]
        with self.assertRaises(jira_watermark.FieldReadError) as missing:
            self.prepare(packet)
        self.assertEqual('unreturned', missing.exception.observations[field]['state'])
        packet['snapshot']['field_readbacks'] = [{'issue_key': ISSUE, 'field_id': field, 'http_status': 403,
                                                  'source_ref': 'fixture:denied'}]
        with self.assertRaises(jira_watermark.FieldReadError) as denied:
            self.prepare(packet)
        self.assertEqual('forbidden', denied.exception.observations[field]['state'])
        del packet['snapshot']['field_readbacks']
        fields[field] = 'b' * 32
        with self.assertRaisesRegex(ValueError, '四项标记与当前 run 不符'):
            self.prepare(packet)
        fields[field] = marker['expected_fields'][field]
        self.assertFalse(jira_backfill.state_path(self.base).exists())

        prepared = self.prepare(packet)
        self.assertEqual(prepared['status'], 'intent')
        with self.assertRaisesRegex(ValueError, '先执行 backfill-readback'):
            jira_status.prepare(self.base, ISSUE, 'tests_passed', packet['snapshot'])
        fields.update(prepared['native_request']['fields'], updated=time_ago())
        self.assertEqual(jira_backfill.readback(self.base, ISSUE, packet)['status'], 'verified')
        after = task_store.read_task(self.base, ISSUE)
        self.assertEqual((after['run_id'], after['stage']), (active['run_id'], active['stage']))
        self.assertEqual(execution.status(self.base)['status'], 'occupied')

    def test_jira_rejects_new_conflict_and_immutable_issue_mismatch(self):
        packet = self.backfill_packet()
        plan = jira_backfill.plan(self.base, ISSUE, packet)
        packet.update(plan_digest=plan['digest'], authorization=confirmation(plan['digest']), operation_id='op-jira-90001')
        packet['snapshot']['issue']['fields'][FIELD]['content'].clear()
        with self.assertRaisesRegex(ValueError, '已变化'):
            jira_backfill.prepare(self.base, ISSUE, packet)
        self.prepare(packet)
        packet['snapshot']['issue']['id'] = '99999'
        with self.assertRaisesRegex(ValueError, '身份不符'):
            jira_backfill.readback(self.base, ISSUE, packet)
        packet['facts']['customer_acceptance'] = packet['facts']['customer_impact']
        with self.assertRaisesRegex(ValueError, '只可补录'):
            jira_backfill.plan(self.base, ISSUE, packet)

    def assistance_packet(self):
        snapshot = issue_snapshot(self.base, kind='10011')
        snapshot['issue']['fields']['customfield_10372'] = None
        snapshot['field_metadata'] = {'customfield_10372': {
            'operations': ['set'], 'schema': {'type': 'string'}}}
        return {'snapshot': snapshot, 'values': {'original_pr_url': {
                    'value': 'https://github.com/tapdata/tapdata-web/pull/76', 'source_ref': 'fixture:PR-76'}},
                'assistance': {'participation_ref': '研发核实 <变更> & 链接'}}

    def test_story_structured_field_requires_spec_and_preserves_other_changes(self):
        packet = self.backfill_packet()
        url = self.assistance_packet()
        packet.update(values=url['values'], assistance=url['assistance'])
        snapshot = packet['snapshot']
        snapshot['field_metadata'].update(url['snapshot']['field_metadata'])
        snapshot['issue']['fields']['customfield_10372'] = None
        plan = jira_backfill.plan(self.base, ISSUE, packet)
        self.assertEqual('10010', plan['request']['issue_type_id'])
        self.assertEqual(packet['values']['original_pr_url']['value'], plan['request']['fields']['customfield_10372'])
        config, spec = jira_backfill.jira_collect.config(self.base, {'task_class': 'feature_change'})
        del spec['fields']['original_pr_url']
        with mock.patch.object(jira_backfill.jira_collect, 'config', return_value=(config, spec)):
            partial = jira_backfill.plan(self.base, ISSUE, packet)
        self.assertIn('original_pr_url', partial['unavailable'])
        self.assertEqual({FIELD}, partial['request']['fields'].keys())
        self.assertNotIn('fixture:PR-76', partial['assistance']['body'])

    def test_duplicate_and_unreturned_values_never_authorize_overwriting(self):
        for packet, key in ((self.assistance_packet(), 'customfield_10372'), (self.backfill_packet(), FIELD)):
            with self.subTest(key=key):
                fields = packet['snapshot']['issue']['fields']
                current = fields[key]
                mapped = {'id': key, 'value': '已有值'}
                for container in ([mapped], {'name': mapped}):
                    fields['customFields'] = container
                    plan = jira_backfill.plan(self.base, ISSUE, packet)
                    self.assertEqual({}, plan['request']['fields'])
                    self.assertIn('冲突', str(plan['unavailable']))
                del fields[key]
                fields['customFields'] = [{'id': key}]
                self.assertEqual('no_changes', self.prepare(packet)['status'])
                fields[key] = {'id': key}
                self.assertEqual('no_changes', self.prepare(packet)['status'])
                fields['customFields'].append({'id': key, 'value': current})
                self.assertIn(key, jira_backfill.plan(self.base, ISSUE, packet)['request']['fields'])
                fields['customFields'].append(mapped)
                self.assertEqual('no_changes', self.prepare(packet)['status'])

    def test_conflicting_fields_cannot_complete_success_or_rejection(self):
        packet = self.backfill_packet()
        snapshot = packet['snapshot']
        fields = snapshot['issue']['fields']
        prepared = self.prepare(packet)
        target = prepared['native_request']['fields'][FIELD]
        fields['customFields'] = [{'id': FIELD, 'value': target}]
        packet['result'] = 'not_written'
        snapshot['operation_result'] = {'operation_id': packet['operation_id'], 'effect': 'not_written',
                                        'source_ref': 'fixture:reject'}
        with self.assertRaisesRegex(ValueError, '冲突'):
            jira_backfill.readback(self.base, ISSUE, packet)
        del packet['result'], snapshot['operation_result']
        fields['customFields'][0]['value'] = fields[FIELD]
        fields.update({FIELD: target, 'updated': time_ago()})
        with self.assertRaisesRegex(ValueError, '冲突'):
            jira_backfill.readback(self.base, ISSUE, packet)
        del fields[FIELD]
        fields['customFields'] = [{'id': FIELD}]
        with self.assertRaisesRegex(ValueError, '保留原操作'):
            jira_backfill.readback(self.base, ISSUE, packet)
        self.assertIsNone(jira_backfill.prepare(self.base, ISSUE, packet)['native_request'])
        fields['customFields'][0]['value'] = target
        self.assertEqual('verified', jira_backfill.readback(self.base, ISSUE, packet)['status'])

    def test_assistance_only_includes_new_sources_in_mixed_append(self):
        packet = self.backfill_packet()
        packet['facts'] = {'fix_details': packet['facts']['fix_details']}
        fields = packet['snapshot']['issue']['fields']
        fields.update(jira_backfill.plan(self.base, ISSUE, packet)['request']['fields'])
        packet['facts']['fix_details'].append({'text': '新变更', 'source_ref': 'fixture:new'})
        packet['assistance'] = self.assistance_packet()['assistance']
        plan = jira_backfill.plan(self.base, ISSUE, packet)
        self.assertIn('fixture:new', plan['assistance']['body'])
        self.assertNotIn('fixture:pr', plan['assistance']['body'])

    def test_assistance_requires_original_write_attribution_before_dispatch(self):
        packet = self.assistance_packet()
        prepared = self.prepare(packet)
        snapshot = packet['snapshot']
        fields = snapshot['issue']['fields']
        fields.update(prepared['native_request']['fields'], updated=time_ago())
        evidence = {'operation_id': packet['operation_id'], 'author_account_id': 'fixture-user',
                    'effect': 'written', 'source_ref': 'fixture:change-history'}
        for result, details in (('unknown', evidence), (None, None), ('written', dict(evidence, effect='not_written')),
                                (None, dict(evidence, operation_id='op-other-90001')),
                                (None, dict(evidence, author_account_id='other')), (None, dict(evidence, source_ref=''))):
            snapshot['operation_result'] = details
            with self.assertRaisesRegex(ValueError, '归属未核实'):
                jira_backfill.readback(self.base, ISSUE, dict(packet, result=result))
            self.assertIsNone(jira_backfill.prepare_comment(self.base, ISSUE, packet)['native_request'])
            self.assertIsNone(jira_backfill.prepare(self.base, ISSUE, packet)['native_request'])
        snapshot['operation_result'] = evidence
        fields['customFields'] = [{'id': 'customfield_10372', 'value': None}]
        with self.assertRaisesRegex(ValueError, '冲突'):
            jira_backfill.readback(self.base, ISSUE, packet)
        del fields['customFields']
        result = jira_backfill.readback(self.base, ISSUE, dict(packet, result='written'))
        self.assertEqual('ready', result['assistance_status'])
        self.assertEqual(evidence['source_ref'], result['field_write_ref'])
        snapshot['operation_result'] = dict(evidence, effect='not_written')
        with self.assertRaisesRegex(ValueError, '归属未核实'):
            jira_backfill.prepare_comment(self.base, ISSUE, packet)
        del snapshot['operation_result']
        fields['customFields'] = [{'id': 'customfield_10372', 'value': None}]
        with self.assertRaisesRegex(ValueError, '冲突'):
            jira_backfill.prepare_comment(self.base, ISSUE, packet)

    def assisted_fields(self, packet):
        prepared = self.prepare(packet)
        self.assertEqual('waiting_fields', prepared['assistance_status'])
        self.assertIsNone(jira_backfill.prepare_comment(self.base, ISSUE, packet)['native_request'])
        snapshot = packet['snapshot']
        snapshot['issue']['fields'].update(prepared['native_request']['fields'], updated=time_ago(3))
        snapshot['source_ref'] = 'fixture:confirmed-fields'
        snapshot['operation_result'] = {'operation_id': packet['operation_id'], 'effect': 'written',
                                        'author_account_id': 'fixture-user', 'source_ref': 'fixture:edit-response'}
        result = jira_backfill.readback(self.base, ISSUE, packet)
        del snapshot['operation_result']
        self.assertEqual(('intent', 'verified', 'ready'),
                         (result['status'], result['field_status'], result['assistance_status']))
        self.assertEqual('occupied', execution.status(self.base)['status'])
        self.assertEqual(result, jira_backfill.readback(self.base, ISSUE, packet))
        self.assertIsNone(jira_backfill.prepare(self.base, ISSUE, packet)['native_request'])
        return result

    def test_assistance_is_only_authorized_in_the_same_preview(self):
        packet = self.assistance_packet()
        old_plan = jira_backfill.plan(self.base, ISSUE, {'snapshot': packet['snapshot'], 'values': packet['values']})
        plan = jira_backfill.plan(self.base, ISSUE, packet)
        self.assertNotEqual(old_plan['digest'], plan['digest'])
        self.assertIn('Original PR URL', plan['assistance']['body'])
        self.assertIn('fixture:PR-76', plan['assistance']['body'])
        packet.update(operation_id='op-assistance-1', plan_digest=old_plan['digest'],
                      authorization=confirmation(old_plan['digest']))
        with self.assertRaisesRegex(ValueError, '授权已变化'):
            jira_backfill.prepare(self.base, ISSUE, packet)
        self.assertFalse(jira_backfill.state_path(self.base).exists())
        del packet['assistance']
        self.prepare(packet)
        with self.assertRaisesRegex(ValueError, '未授权'):
            jira_backfill.prepare_comment(self.base, ISSUE, packet)

    def test_assistance_unavailable_and_unchanged_fields_never_generate_claims(self):
        packet = self.assistance_packet()
        packet['facts'] = {'issue_analysis': [{'text': '未补齐', 'source_ref': 'fixture:unavailable'}]}
        self.assertNotIn('fixture:unavailable', jira_backfill.plan(self.base, ISSUE, packet)['assistance']['body'])
        packet['snapshot']['issue']['fields']['customfield_10372'] = packet['values']['original_pr_url']['value']
        self.assertNotIn('assistance', jira_backfill.plan(self.base, ISSUE, packet))
        self.assertEqual('no_changes', self.prepare(packet)['status'])
        self.assertFalse(jira_backfill.state_path(self.base).exists())

    def test_assistance_lost_response_handoff_and_guarded_rollback(self):
        from bootstrap import station_compatibility
        from workflow import station_cleanup
        packet = self.assistance_packet()
        self.assisted_fields(packet)
        prepared = jira_backfill.prepare_comment(self.base, ISSUE, packet)
        self.assertIn('&lt;变更&gt; &amp; 链接', prepared['native_request']['body'])
        self.assertIsNone(jira_backfill.prepare_comment(self.base, ISSUE, packet)['native_request'])
        with self.assertRaisesRegex(ValueError, 'backfill-comment-readback'):
            jira_backfill.clear(self.base)
        for scope in ('task', 'station'):
            with self.assertRaisesRegex(ValueError, 'backfill-comment-readback'):
                station_cleanup.plan(self.base, scope)
        self.assertIsNone(task_store.read_task(self.base))
        operation = jira_backfill.command(self.base, ISSUE, 'backfill-status', None)['operations'][0]
        self.assertEqual('backfill-comment-readback', operation['next_step'])
        self.assertNotIn('native_request', operation)
        self.assertEqual('assisted_backfill', jira_backfill.load(self.base)['operations'][operation['operation_id']]['kind'])
        def old_version():
            def target_tree(args, **kwargs):
                return mock.Mock(returncode=0, stdout='' if args[-1] == jira_backfill.ASSISTANCE_CONTRACT else args[-1])
            with mock.patch.object(station_compatibility, 'load_station_registry', return_value=[str(self.base.resolve())]), \
                    mock.patch.object(station_compatibility.subprocess, 'run', side_effect=target_tree):
                station_compatibility.check_jira_backfill(self.product, 'old')
        with self.assertRaisesRegex(ValueError, '先核实原补录字段和协助说明'):
            old_version()
        comment = {'id': '1234', 'author': {'accountId': 'fixture-user'},
                   'body': prepared['native_request']['rest_body']['body']}
        recovery = {'operation_id': operation['operation_id'], 'snapshot': packet['snapshot']}
        snapshot = recovery['snapshot']
        snapshot.update(source_ref='fixture:comment', comments=[comment])
        with self.assertRaisesRegex(ValueError, '完整回读'):
            jira_backfill.readback_comment(self.base, ISSUE, recovery)
        snapshot['comments_complete'] = True
        for rows in ([], [comment, dict(comment, id='1235')], [dict(comment, author={'accountId': 'wrong'})]):
            snapshot['comments'] = rows
            with self.assertRaisesRegex(ValueError, '唯一定位'):
                jira_backfill.readback_comment(self.base, ISSUE, recovery)
        snapshot['comments'] = [comment]
        with mock.patch.dict(os.environ, {execution.SESSION_ENV: 'c' * 32}):
            with self.assertRaisesRegex(ValueError, '已有执行接管者'):
                jira_backfill.readback_comment(self.base, ISSUE, recovery)
            execution.claim(self.base, '接替会话', execution.status(self.base)['control_digest'],
                            'fixture:stopped', 'fixture:decision')
            settled = jira_backfill.readback_comment(self.base, ISSUE, recovery)
            self.assertEqual(('verified', 'fixture:confirmed-fields', 'fixture:comment'),
                             (settled['status'], settled['field_readback_ref'], settled['comment_ref']))
            self.assertEqual(settled, jira_backfill.readback_comment(self.base, ISSUE, recovery))
            self.assertEqual('unclaimed', execution.status(self.base)['status'])
        old_version()
        self.assertEqual('backfill', jira_backfill.load(self.base)['operations'][operation['operation_id']]['kind'])
        jira_backfill.clear(self.base)

    def test_assistance_retains_created_id_and_checks_exact_author_and_content(self):
        packet = self.assistance_packet()
        self.assisted_fields(packet)
        for prop, value in (('customfield_10372', 'different'), ('assignee', {'accountId': 'other'})):
            stale = copy.deepcopy(packet)
            stale['snapshot']['issue']['fields'][prop] = value
            with self.assertRaises(ValueError):
                jira_backfill.prepare_comment(self.base, ISSUE, stale)
        request = jira_backfill.prepare_comment(self.base, ISSUE, packet)['native_request']
        packet['result'] = 'created'
        snapshot = packet['snapshot']
        snapshot['comment'] = {'id': '567'}
        self.assertEqual('created', jira_backfill.readback_comment(self.base, ISSUE, packet)['assistance_status'])
        del packet['result']
        snapshot['source_ref'] = 'fixture:comment-get'
        comment = {'id': '567', 'author': {'accountId': 'fixture-user'}, 'body': request['body']}
        for change in ({'id': '568'}, {'author': {'accountId': 'wrong'}},
                       {'body': request['body'].replace('Original PR URL', 'changed')}):
            snapshot['comment'] = {**comment, **change}
            with self.assertRaises(ValueError):
                jira_backfill.readback_comment(self.base, ISSUE, packet)
        snapshot['comment'] = comment
        self.assertEqual('verified', jira_backfill.readback_comment(self.base, ISSUE, packet)['assistance_status'])
        self.assertIsNone(jira_backfill.prepare_comment(self.base, ISSUE, packet)['native_request'])

    def test_assistance_requires_rejection_of_the_correct_write(self):
        packet = self.assistance_packet()
        result = self.assisted_fields(packet)
        jira_backfill.prepare_comment(self.base, ISSUE, packet)
        packet['result'] = 'not_written'
        packet['snapshot']['operation_result'] = {'operation_id': packet['operation_id'],
                                                'effect': 'not_written', 'source_ref': 'fixture:rejection'}
        with self.assertRaisesRegex(ValueError, '明确未写入'):
            jira_backfill.readback_comment(self.base, ISSUE, packet)
        packet['snapshot']['operation_result']['operation_id'] = result['comment_operation_id']
        settled = jira_backfill.readback_comment(self.base, ISSUE, packet)
        self.assertEqual(('partial', 'verified', 'not_written'),
                         (settled['status'], settled['field_status'], settled['assistance_status']))
        self.assertEqual('unclaimed', execution.status(self.base)['status'])

    def test_assistance_is_cancelled_when_fields_were_not_written(self):
        packet = self.assistance_packet()
        self.prepare(packet)
        packet['result'] = 'not_written'
        packet['snapshot']['operation_result'] = {'operation_id': packet['operation_id'],
                                                'effect': 'not_written', 'source_ref': 'fixture:rejection'}
        self.assertEqual('not_required', jira_backfill.readback(self.base, ISSUE, packet)['assistance_status'])
        self.assertIsNone(jira_backfill.prepare_comment(self.base, ISSUE, packet)['native_request'])
        self.assertEqual('unclaimed', execution.status(self.base)['status'])

    def test_assistance_in_active_run_keeps_original_claim_and_rejects_stale_ownership(self):
        task = {'issue_key': ISSUE, 'run_id': ISSUE + '-12345678', 'stage': 'pr_review',
                'task_class': 'defect_fix', 'repositories': [], 'history': [], 'pending': None,
                'facts': {'jira_routing': {'issue_id': '123', 'issue_type_id': '10011', 'issue_type_name': 'Bug',
                                           'task_class': 'defect_fix', 'source_ref': 'fixture:issue'}}}
        save_task(self.base, task)
        marker = jira_watermark.status(self.base, task_store.read_task(self.base, ISSUE))
        packet = self.assistance_packet()
        snapshot = packet['snapshot']
        snapshot['issue']['id'] = marker['ownership']['issue_id']
        fields = snapshot['issue']['fields']
        fields.update(marker['expected_fields'], status={'name': '正在进行'})
        self.assisted_fields(packet)
        fields[marker['marker_fields']['station']] = 'b' * 32
        with self.assertRaises(ValueError):
            jira_backfill.prepare_comment(self.base, ISSUE, packet)
        fields.update(marker['expected_fields'])
        prepared = jira_backfill.prepare_comment(self.base, ISSUE, packet)
        snapshot['comment'] = {'id': '22', 'author': {'accountId': 'fixture-user'},
                               'body': prepared['native_request']['body']}
        packet['result'] = 'created'
        snapshot['source_ref'] = 'fixture:comment-post'
        receipt = jira_backfill.readback_comment(self.base, ISSUE, packet)
        self.assertEqual(('intent', 'created', '22'), (receipt['status'], receipt['assistance_status'], receipt['comment_id']))
        self.assertEqual(receipt, jira_backfill.readback_comment(self.base, ISSUE, packet))
        del packet['result']
        with self.assertRaisesRegex(ValueError, '独立回读'):
            jira_backfill.readback_comment(self.base, ISSUE, packet)
        snapshot['source_ref'] = 'fixture:comment-get'
        self.assertEqual('verified', jira_backfill.readback_comment(self.base, ISSUE, packet)['status'])
        self.assertEqual('occupied', execution.status(self.base)['status'])
        self.assertEqual(task['run_id'], task_store.read_task(self.base, ISSUE)['run_id'])


if __name__ == '__main__':
    unittest.main()

#!/usr/bin/env python3
"""接管 Jira 版本水印：本地意图、回读与 Product Root 版本测试。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bootstrap import product_version, station_compatibility  # noqa: E402
from workflow import jira_watermark, project_rules, task_store  # noqa: E402
from station_fixture import save_task as save_station_task, source_product


class JiraWatermarkTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ao-jira-watermark-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.product = self.base / "product"
        shutil.copytree(ROOT / "projects" / "tapdata", self.product / "projects" / "tapdata")
        source_product(self.product)
        (self.product / ".agentic-ops-source").write_text("source\n")
        # 旧版单字段记录仍可按原意图回读；新协议另有专项场景。
        profile_path = self.product / "projects/tapdata/profile.json"
        profile = json.loads(profile_path.read_text())
        profile["jira"]["takeover_watermark"]["schema_version"] = 1
        profile["jira"]["takeover_watermark"].pop("marker_fields", None)
        profile_path.write_text(json.dumps(profile))
        shutil.copytree(ROOT / "contracts", self.product / "contracts")
        shutil.copy2(ROOT / ".gitignore", self.product / ".gitignore")
        subprocess.run(["git", "init", "-q", "-b", "develop"], cwd=self.product, check=True)
        subprocess.run(["git", "add", "."], cwd=self.product, check=True)
        subprocess.run(
            ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "-qm", "fixture"],
            cwd=self.product, check=True,
        )
        (self.base / ".agenticops").mkdir()
        task_store._write_json_atomic(
            self.base / ".agenticops/station.json",
            {"project": "tapdata", "product_root": str(self.product)},
        )
        self.task = {
            "issue_key": "TAP-123", "run_id": "run-0123456789ab", "task_class": "defect_fix",
            "stage": "waiting_takeover", "facts": {}, "repositories": [], "pending": None, "history": [],
        }
        save_station_task(self.base, self.task, ownership=False)


    def test_product_git_facts_ignore_foreign_repository_environment(self):
        foreign = self.base / "foreign"
        subprocess.run(["git", "clone", "-q", str(self.product), str(foreign)], check=True)
        subprocess.run(["git", "checkout", "-qb", "foreign"], cwd=foreign, check=True)
        manifest = self.product / "contracts/station-state-compatibility.json"
        old_epoch = json.loads(manifest.read_text())["station_state_epoch"]
        manifest.write_text(json.dumps({"station_state_epoch": old_epoch + 1}))
        for repo in (self.product, foreign):
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Test",
                            "commit", "--allow-empty", "-qm", "fixture-next"], cwd=repo, check=True)
        expected = product_version.describe(self.product)
        for environment in ({"GIT_DIR": str(foreign / ".git"), "GIT_WORK_TREE": str(foreign)},
                            {"GIT_CONFIG_COUNT": "invalid"}):
            with self.subTest(environment=environment), mock.patch.dict(os.environ, environment):
                inherited = dict(os.environ)
                with self.subTest(fact="version"):
                    self.assertEqual(expected, product_version.describe(self.product))
                with self.subTest(fact="epoch"):
                    self.assertEqual(old_epoch + 1, station_compatibility.manifest_at_ref(self.product, "HEAD")["station_state_epoch"])
                with self.subTest(fact="upgrade"), self.assertRaisesRegex(ValueError, "工位登记清单缺失"):
                    station_compatibility.check_upgrade(self.product, "HEAD~1", "HEAD")
                result = subprocess.run([sys.executable, str(ROOT / "bootstrap/product_version.py"),
                    "--product-root", str(self.product)], cwd=self.base, capture_output=True, text=True)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(expected, result.stdout.strip())
                self.assertEqual(inherited, dict(os.environ))

    def snapshot(self, value=None, issue_type_id="10011"):
        fields = {"issuetype": {"id": issue_type_id, "name": "Bug"}}
        if value is not None:
            fields["customfield_10421"] = value
        return {"source_ref": "fixture:jira/TAP-123", "issue": {"key": "TAP-123", "fields": fields}}

    def test_prepare_then_verified_readback(self):
        from workflow import archive_store
        reservation = archive_store.reserve(self.base, self.task['issue_key'], self.task['run_id'])
        record = jira_watermark.prepare(self.base, "TAP-123", self.snapshot())
        self.assertEqual(record["outcome"], "ready")
        self.assertEqual(record["field_id"], "customfield_10421")
        self.assertEqual(record["native_request"]["issue_key"], "TAP-123")
        version = record["version"]
        self.assertEqual(record["native_request"]["fields"], {"customfield_10421": version})
        self.assertEqual(record["payload_digest"], jira_watermark.payload_digest("customfield_10421", version))
        done = jira_watermark.complete(self.base, "TAP-123", "unknown", self.snapshot(version))
        self.assertEqual(done["outcome"], "verified")
        self.assertEqual(jira_watermark.takeover_warnings(self.base, self.task), [])
        self.assertEqual([], list(reservation.iterdir()))

    def test_matching_readback_skips_external_write(self):
        version = product_version.describe(self.product)
        record = jira_watermark.prepare(self.base, "TAP-123", self.snapshot(version))
        self.assertEqual(record["outcome"], "verified")
        self.assertEqual(record["reason"], "already_current")
        self.assertNotIn("native_request", record)

    def test_unverified_write_can_converge_by_readback_without_rewrite(self):
        jira_watermark.prepare(self.base, "TAP-123", self.snapshot())
        result = jira_watermark.complete(self.base, "TAP-123", "unknown", self.snapshot("old-version"))
        self.assertEqual(result["outcome"], "unknown")
        self.assertTrue(jira_watermark.takeover_warnings(self.base, self.task))
        repeated = jira_watermark.prepare(self.base, "TAP-123", self.snapshot())
        self.assertTrue(repeated["repeated"])
        self.assertEqual(repeated["outcome"], "unknown")
        resolved = jira_watermark.complete(self.base, "TAP-123", "unknown", self.snapshot(result["version"]))
        self.assertEqual(resolved["outcome"], "verified")
        self.assertNotIn("native_request", resolved)

    def test_external_error_message_is_redacted(self):
        jira_watermark.prepare(self.base, "TAP-123", self.snapshot())
        result = jira_watermark.complete(
            self.base, "TAP-123", "failed", self.snapshot("old-version"), "password=do-not-store"
        )
        self.assertEqual(result["message"], "外部错误信息含敏感内容，原文未保存")

    def test_unconfigured_issue_type_and_dirty_product_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "事务类型"):
            jira_watermark.prepare(self.base, "TAP-123", self.snapshot(issue_type_id="99999"))
        (self.product / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "未提交改动"):
            product_version.describe(self.product)

    def test_readback_rejects_changed_issue_type_or_product_version(self):
        record = jira_watermark.prepare(self.base, "TAP-123", self.snapshot())
        with self.assertRaisesRegex(ValueError, "工作项类型"):
            jira_watermark.complete(self.base, "TAP-123", "unknown", self.snapshot(
                record["version"], issue_type_id="10008"
            ))
        (self.product / "next.txt").write_text("next\n", encoding="utf-8")
        subprocess.run(["git", "add", "next.txt"], cwd=self.product, check=True)
        subprocess.run(
            ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "-qm", "next"],
            cwd=self.product, check=True,
        )
        stale = jira_watermark.complete(self.base, "TAP-123", "unknown", self.snapshot(record["version"]))
        self.assertEqual(stale["outcome"], "stale")

    def test_incomplete_verified_record_fails_closed(self):
        path = jira_watermark.state_path(self.base, self.task)
        task_store._write_json_atomic(
            path,
            {"schema_version": 1, "issue_key": "TAP-123", "run_id": self.task["run_id"],
             "watermark": {"outcome": "verified", "reason": "forged"}},
        )
        with self.assertRaisesRegex(ValueError, "缺少必要字段"):
            jira_watermark.takeover_warnings(self.base, self.task)

    def test_missing_project_watermark_configuration_fails_closed(self):
        profile_path = self.product / "projects" / "tapdata" / "profile.json"
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        del profile["jira"]["takeover_watermark"]
        profile_path.write_text(json.dumps(profile), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "takeover_watermark"):
            project_rules.load_profile(root=self.product, project="tapdata")


class TerminalWatermarkTests(unittest.TestCase):
    setUp = JiraWatermarkTests.setUp
    snapshot = JiraWatermarkTests.snapshot

    def test_terminal_failed_stays_unknown_until_original_readback(self):
        from workflow import external_sync, station_resources
        record = jira_watermark.prepare(self.base, "TAP-123", self.snapshot())
        jira_watermark.complete(self.base, "TAP-123", "failed", self.snapshot("old"))
        self.task.update(stage="completed", outcome="completed")
        save_station_task(self.base, self.task, ownership=False)
        with self.assertRaisesRegex(ValueError, "未知"):
            station_resources.verify_known_external(self.base, self.task)
        with self.assertRaises(ValueError):
            jira_watermark.prepare(self.base, "TAP-123", self.snapshot())
        result = jira_watermark.complete(self.base, "TAP-123", "unknown", self.snapshot(record["version"]))
        self.assertEqual(result["outcome"], "verified")
        station_resources.verify_known_external(self.base, self.task)

    def test_stale_product_does_not_hide_unknown_original_write(self):
        from workflow import external_sync, station_resources
        record = jira_watermark.prepare(self.base, "TAP-123", self.snapshot())
        self.task.update(stage="completed", outcome="completed")
        save_station_task(self.base, self.task, ownership=False)
        subprocess.run(["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "--allow-empty", "-qm", "next"], cwd=self.product, check=True)
        stale = jira_watermark.complete(self.base, "TAP-123", "unknown", self.snapshot("different"))
        self.assertEqual(stale["outcome"], "stale")
        with self.assertRaisesRegex(ValueError, "未知"):
            station_resources.verify_known_external(self.base, self.task)
        jira_watermark.complete(self.base, "TAP-123", "unknown", self.snapshot(record["version"]))
        station_resources.verify_known_external(self.base, self.task)
        action = next(row for row in external_sync.actions(self.base, self.task)["sync_actions"] if row["id"] == "agenticops_version")
        self.assertTrue(action["original_target_observed"])
        self.assertEqual(action["next_action"], "manual_handoff")


class FourMarkerTests(unittest.TestCase):
    def setUp(self):
        JiraWatermarkTests.setUp(self)
        path = self.product / "projects/tapdata/profile.json"
        profile = json.loads(path.read_text())
        profile['jira']['takeover_watermark'] = json.loads((ROOT / 'projects/tapdata/profile.json').read_text())['jira']['takeover_watermark']
        path.write_text(json.dumps(profile))
        subprocess.run(['git', 'add', '.'], cwd=self.product, check=True)
        subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'markers'], cwd=self.product, check=True)

    def snapshot(self, values=None):
        fields = dict.fromkeys(['customfield_10421', 'customfield_10366', 'customfield_10462', 'customfield_10365'])
        fields.update(values or {})
        fields['issuetype'] = {'id': '10011'}
        return {'site': 'https://tapdata.atlassian.net', 'source_ref': 'fixture:jira/read', 'issue': {'id': '123', 'key': 'TAP-123', 'fields': fields},
                'current_user': {'accountId': 'jira-login', 'displayName': '登录研发', 'active': True, 'source_ref': 'fixture:jira/myself'}}

    def test_missing_product_identity_blocks_marker_intent(self):
        (self.product / ".local/product.json").unlink()
        before = task_store.read_task(self.base, "TAP-123")
        with self.assertRaisesRegex(ValueError, "产品身份"):
            jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        self.assertFalse(jira_watermark.state_path(self.base, self.task).exists())
        self.assertEqual(before, task_store.read_task(self.base, "TAP-123"))

    def test_four_field_write_readback_and_resume_preserves_original(self):
        record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        self.assertEqual(4, len(record['native_request']['fields']))
        self.assertEqual('a'*32, record['expected_fields']['customfield_10462'])
        self.assertEqual(self.task['run_id'], record['expected_fields']['customfield_10365'])
        self.assertFalse(jira_watermark.summary_ready(self.base, self.task))
        readback = self.snapshot(record['expected_fields'])
        result = jira_watermark.complete(self.base, 'TAP-123', 'unknown', readback)
        self.assertTrue(jira_watermark.summary_ready(self.base, self.task))
        self.assertEqual('verified', result['outcome'])
        with mock.patch.object(product_version, 'describe', side_effect=ValueError('升级后的产品不应刷新原版本')):
            repeated = jira_watermark.prepare(self.base, 'TAP-123', readback)
        self.assertEqual(record['expected_fields'], repeated['expected_fields'])
        self.assertNotIn('native_request', repeated)
        # Jira 时区和毫秒表示差异不应导致误判。
        readback['issue']['fields']['customfield_10366'] = jira_watermark.marker_time(record['expected_fields']['customfield_10366']).isoformat(timespec='milliseconds')
        self.assertEqual('verified', jira_watermark.complete(self.base, 'TAP-123', 'unknown', readback)['outcome'])

    def test_partial_readback_or_lost_ownership_blocks_summary(self):
        record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        partial = self.snapshot(record['expected_fields'])
        del partial['issue']['fields']['customfield_10462']
        with self.assertRaisesRegex(ValueError, '不完整'):
            jira_watermark.complete(self.base, 'TAP-123', 'unknown', partial)
        changed = dict(record['expected_fields'], customfield_10462='b'*32, customfield_10365='TAP-123-other')
        result = jira_watermark.complete(self.base, 'TAP-123', 'unknown', self.snapshot(changed))
        self.assertEqual('unknown', result['outcome'])
        self.assertNotIn('native_request', result)
        self.assertFalse(jira_watermark.summary_ready(self.base, self.task))
        self.assertEqual(record['expected_fields'], result['expected_fields'])
        from workflow import external_sync
        action = next(row for row in external_sync.actions(self.base, self.task)['sync_actions']
                      if row['kind'] == 'agenticops_version')
        self.assertFalse(action['original_target_observed'])

    def test_native_success_closes_marker_write_but_requires_current_ownership(self):
        from workflow import quality

        record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        receipt = {'site': 'https://tapdata.atlassian.net', 'source_ref': 'jira:marker-write',
                   'operation_id': jira_watermark.operation_id(self.task),
                   'request_digest': quality.digest(record['native_request']), 'method': 'PUT',
                   'path': '/rest/api/3/issue/TAP-123', 'http_status': 204}
        completed = jira_watermark.complete(self.base, 'TAP-123', 'succeeded', receipt)
        self.assertEqual('jira:marker-write', completed['write_ref'])
        self.assertFalse(jira_watermark.summary_ready(self.base, self.task))
        self.assertNotIn('native_request', completed)
        with self.assertRaisesRegex(ValueError, '禁止重复写入'):
            jira_watermark.prepare(self.base, 'TAP-123', dict(self.snapshot(), not_applied_ref='jira:conflict'))
        observed = jira_watermark.complete(self.base, 'TAP-123', 'unknown', self.snapshot(record['expected_fields']))
        self.assertEqual('jira:marker-write', observed['write_ref'])
        self.assertTrue(jira_watermark.summary_ready(self.base, self.task))

    def test_minute_readback_recovers_original_intent_without_rewriting_payload(self):
        from workflow import external_sync
        original_time = '2026-10-27T19:52:44+0800'
        with mock.patch.object(jira_watermark, 'now', return_value=original_time):
            record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        original_fields = record['native_request']['fields'].copy()
        original_digest = record['payload_digest']
        # 先留下未知回执，再沿原 run 恢复；不重新生成写入意图。
        jira_watermark.complete(self.base, 'TAP-123', 'unknown', self.snapshot())
        for value in ('2026-10-27T19:52:00.000+0800', '2026-10-27T11:52:13.987Z',
                      '2026-10-28T01:52:59.999+1400'):
            with self.subTest(value=value):
                observed = self.snapshot(dict(original_fields, customfield_10366=value))
                result = jira_watermark.prepare(self.base, 'TAP-123', observed)
                self.assertEqual('verified', result['outcome'])
                self.assertNotIn('native_request', result)
                self.assertEqual(original_fields, result['expected_fields'])
                self.assertEqual(original_digest, result['payload_digest'])
                self.assertEqual(original_time, result['at'])
                self.assertEqual(value, result['readback_fields']['customfield_10366'])
                # 重新加载也使用相同规则，不能只在 complete 时放行。
                loaded = jira_watermark.status(self.base, self.task)
                self.assertEqual('verified', loaded['outcome'])
                self.assertTrue(jira_watermark.summary_ready(self.base, self.task))
                self.assertNotIn('agenticops_version', [row['kind'] for row in
                    external_sync.actions(self.base, self.task)['sync_actions']])

    def test_minute_readback_keeps_boundaries_and_other_markers_strict(self):
        with mock.patch.object(jira_watermark, 'now', return_value='2026-10-27T19:52:44+0800'):
            record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        cases = [('customfield_10366', value) for value in (
            '2026-10-27T19:51:59.999+0800', '2026-10-27T19:53:00+0800',
            '2026-10-27T19:52:00Z', None)]
        cases += [(key, 'other') for key in ('customfield_10421', 'customfield_10462', 'customfield_10365')]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                observed = self.snapshot(dict(record['expected_fields'], **{key: value}))
                result = jira_watermark.complete(self.base, 'TAP-123', 'unknown', observed)
                self.assertEqual('unknown', result['outcome'])
                self.assertFalse(jira_watermark.summary_ready(self.base, self.task))
                self.assertEqual(record['expected_fields'], result['expected_fields'])
                self.assertNotIn('native_request', result)
        for value in ('2026-10-27T19:52:00', 'invalid'):
            with self.subTest(invalid=value), self.assertRaisesRegex(ValueError, '带时区'):
                jira_watermark.complete(self.base, 'TAP-123', 'unknown',
                    self.snapshot(dict(record['expected_fields'], customfield_10366=value)))


    def test_previous_run_requires_bound_resolution_and_current_coordination(self):
        prior = {'customfield_10421': 'old-version', 'customfield_10366': '2026-01-01T00:00:00Z',
                 'customfield_10462': 'b'*32, 'customfield_10365': 'TAP-123-old'}
        snapshot = self.snapshot(prior)
        with self.assertRaisesRegex(ValueError, '已有其它接管归属|残缺'):
            jira_watermark.prepare(self.base, 'TAP-123', snapshot)
        snapshot['previous_takeover'] = {'observed_fields': prior, 'evidence_ref': 'fixture:jira/confirmed-handoff', 'decision_ref': 'fixture:user', 'conflict_check_ref': 'fixture:stopped'}
        record = jira_watermark.prepare(self.base, 'TAP-123', snapshot)
        self.assertEqual(self.task['run_id'], record['expected_fields']['customfield_10365'])
        self.assertEqual(prior, record['previous_fields'])

    def test_same_station_new_run_also_needs_cleanup_evidence(self):
        snapshot = self.snapshot({'customfield_10462': 'a'*32, 'customfield_10365': 'old-run'})
        with self.assertRaisesRegex(ValueError, '已有其它接管归属|残缺'):
            jira_watermark.prepare(self.base, 'TAP-123', snapshot)

    def test_missing_field_or_actor_not_inferred_from_assignee(self):
        snapshot = self.snapshot()
        snapshot['issue']['fields']['assignee'] = {'accountId': 'assignee', 'displayName': '负责人'}
        del snapshot['current_user']
        with self.assertRaisesRegex(ValueError, '登录用户'):
            jira_watermark.prepare(self.base, 'TAP-123', snapshot)
        snapshot = self.snapshot()
        del snapshot['issue']['fields']['customfield_10366']
        with self.assertRaisesRegex(ValueError, '不完整'):
            jira_watermark.prepare(self.base, 'TAP-123', snapshot)

    def test_proven_not_applied_retries_original_payload_only(self):
        record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        self.assertEqual('unknown', jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())['outcome'])
        snapshot = self.snapshot()
        snapshot['not_applied_ref'] = 'fixture:request-rejected-no-write'
        retried = jira_watermark.prepare(self.base, 'TAP-123', snapshot)
        self.assertEqual('ready', retried['outcome'])
        self.assertEqual(record['native_request'], retried['native_request'])
        snapshot['issue']['fields']['customfield_10365'] = 'another-run'
        with self.assertRaisesRegex(ValueError, '原写前观察|残缺'):
            jira_watermark.prepare(self.base, 'TAP-123', snapshot)
        self.assertNotIn('native_request', jira_watermark.status(self.base, self.task))

    def test_legacy_verified_is_preserved_and_upgraded_without_replacing_version(self):
        rules = jira_watermark.config(self.base)
        legacy_rules = dict(rules, schema_version=1)
        legacy_rules.pop('marker_fields')
        with mock.patch.object(jira_watermark, 'config', return_value=legacy_rules):
            legacy = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        with self.assertRaisesRegex(ValueError, '旧版水印'):
            jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        observed = self.snapshot({'customfield_10421': legacy['version']})
        jira_watermark.complete(self.base, 'TAP-123', 'unknown', observed)
        self.assertFalse(jira_watermark.summary_ready(self.base, self.task))
        observed['previous_takeover'] = {'observed_fields': {k:v for k,v in observed['issue']['fields'].items() if k.startswith('customfield_')},
                                         'evidence_ref': 'fixture:legacy-run-observed'}
        with self.assertRaisesRegex(ValueError, '残缺'):
            jira_watermark.prepare(self.base, 'TAP-123', observed)
        # 原生工具在人工核实后补齐同一旧 run，再采用四项归属，不猜测缺值。
        observed['issue']['fields'].update(customfield_10366=legacy['at'],
            customfield_10462='a'*32, customfield_10365=self.task['run_id'])
        with mock.patch.object(product_version, 'describe', side_effect=AssertionError('不刷新接管版本')):
            upgraded = jira_watermark.prepare(self.base, 'TAP-123', observed)
        self.assertEqual(legacy['version'], upgraded['version'])
        self.assertEqual(legacy['at'], upgraded['expected_fields']['customfield_10366'])
        self.assertIn('legacy_watermark', jira_watermark.load_state(self.base, self.task))

    def test_takeover_cli_reports_missing_fields_without_requiring_a_run(self):
        import io
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        from workflow import task as task_cli, station
        snapshot = self.snapshot()
        del snapshot['issue']['fields']['customfield_10365']
        rules = jira_watermark.config(self.base)
        observations = jira_watermark.field_observations(snapshot, rules)
        error = jira_watermark.FieldReadError(observations)
        args = SimpleNamespace(explicit_branch=[], issue_key='TAP-123', task_class='defect_fix',
            version='develop', profile='full-application', optional_repository=[], jira_input=None,
            continuation_input=None, dir=str(self.base), operation_id='op-fixture-takeover', expected_revision=0)
        output = io.StringIO()
        with mock.patch.object(station, 'takeover', side_effect=error), redirect_stdout(output):
            self.assertEqual(2, task_cli.cmd_takeover(args))
        result = json.loads(output.getvalue())
        self.assertEqual(['customfield_10365'], result['read_request']['fields'])
        self.assertTrue(result['independent_read_only_allowed'])
        self.assertNotIn('native_request', result)
        self.assertIn('不自动打开浏览器', result['recovery'])

    def test_connector_explicit_null_omission_and_native_supplement(self):
        snapshot = self.snapshot()
        ids = list(snapshot['issue']['fields'])[:-1]
        snapshot['issue']['fields'] = {'issuetype': {'id': '10011'}, 'customFields': {
            'label-' + key: {'id': key, 'value': None} for key in ids}}
        rules = jira_watermark.config(self.base)
        self.assertEqual(dict.fromkeys(ids), jira_watermark.marker_values({}, rules, snapshot))
        key = ids[0]
        del snapshot['issue']['fields']['customFields']['label-' + key]['value']
        with self.assertRaises(jira_watermark.FieldReadError) as raised:
            jira_watermark.prepare(self.base, 'TAP-123', snapshot)
        self.assertEqual('unreturned', raised.exception.observations[key]['state'])
        self.assertEqual('missing', jira_watermark.status(self.base, self.task)['outcome'])
        snapshot['field_readbacks'] = [{'issue_key': 'TAP-123', 'field_id': key,
            'source_ref': 'fixture:rest/field', 'http_status': 403}]
        with self.assertRaises(jira_watermark.FieldReadError) as raised:
            jira_watermark.prepare(self.base, 'TAP-123', snapshot)
        self.assertEqual('forbidden', raised.exception.observations[key]['state'])
        snapshot['field_readbacks'][0].update(http_status=200, issue={'key': 'TAP-123', 'fields': {key: None}})
        prepared = jira_watermark.prepare(self.base, 'TAP-123', snapshot)
        self.assertEqual('ready', prepared['outcome'])
        self.assertEqual(4, len(prepared['native_request']['fields']))

    def test_unreadable_after_verified_invalidates_completion_without_rewrite(self):
        record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        observed = self.snapshot(record['expected_fields'])
        jira_watermark.complete(self.base, 'TAP-123', 'unknown', observed)
        del observed['issue']['fields']['customfield_10365']
        with self.assertRaises(jira_watermark.FieldReadError):
            jira_watermark.prepare(self.base, 'TAP-123', observed)
        pending = jira_watermark.status(self.base, self.task)
        self.assertEqual('unknown', pending['outcome'])
        self.assertNotIn('native_request', pending)
        self.assertFalse(jira_watermark.summary_ready(self.base, self.task))
        self.assertEqual(record['expected_fields'], pending['expected_fields'])
        self.assertEqual('verified', jira_watermark.complete(self.base, 'TAP-123', 'unknown',
            self.snapshot(record['expected_fields']))['outcome'])

    def test_supplement_cannot_assert_empty_without_native_value_or_other_issue(self):
        snapshot = self.snapshot()
        key = 'customfield_10365'
        del snapshot['issue']['fields'][key]
        read = {'issue_key': 'TAP-123', 'field_id': key, 'source_ref': 'fixture:rest', 'http_status': 200,
                'issue': {'key': 'TAP-123', 'fields': {}}}
        snapshot['field_readbacks'] = [read]
        with self.assertRaises(jira_watermark.FieldReadError):
            jira_watermark.prepare(self.base, 'TAP-123', snapshot)
        read['issue'] = {'key': 'TAP-999', 'fields': {key: None}}
        with self.assertRaisesRegex(ValueError, '原生'):
            jira_watermark.prepare(self.base, 'TAP-123', snapshot)

    def test_supplement_cannot_mask_explicit_other_owner(self):
        record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        observed = self.snapshot(dict(record['expected_fields'], customfield_10365='other-run'))
        observed['field_readbacks'] = [{'issue_key': 'TAP-123', 'field_id': 'customfield_10365',
            'source_ref': 'fixture:older-read', 'http_status': 200,
            'issue': {'key': 'TAP-123', 'fields': {'customfield_10365': self.task['run_id']}}}]
        with self.assertRaisesRegex(ValueError, '冲突'):
            jira_watermark.complete(self.base, 'TAP-123', 'unknown', observed)
        self.assertFalse(jira_watermark.summary_ready(self.base, self.task))
        self.assertNotIn('native_request', jira_watermark.status(self.base, self.task))

    def test_verified_then_cleared_cannot_rearm_even_after_restart(self):
        record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        jira_watermark.complete(self.base, 'TAP-123', 'unknown', self.snapshot(record['expected_fields']))
        cleared = self.snapshot()
        jira_watermark.complete(self.base, 'TAP-123', 'unknown', cleared)
        cleared['not_applied_ref'] = 'fixture:contradicts-observed-success'
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, '已.*核验|曾.*核验'):
                jira_watermark.prepare(self.base, 'TAP-123', cleared)
            self.assertNotIn('native_request', jira_watermark.status(self.base, self.task))

    def test_invalid_field_after_verified_does_not_keep_completion(self):
        record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        jira_watermark.complete(self.base, 'TAP-123', 'unknown', self.snapshot(record['expected_fields']))
        observed = self.snapshot(dict(record['expected_fields'], customfield_10365=42))
        with self.assertRaisesRegex(ValueError, '类型'):
            jira_watermark.complete(self.base, 'TAP-123', 'unknown', observed)
        self.assertFalse(jira_watermark.summary_ready(self.base, self.task))

    def test_legacy_unknown_history_does_not_authorize_retry(self):
        record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        state = jira_watermark.load_state(self.base, self.task)
        del state['watermark']['verified_ref']  # 模拟本字段引入前的合法记录。
        task_store._write_json_atomic(jira_watermark.state_path(self.base, self.task), state)
        observed = self.snapshot()
        observed['not_applied_ref'] = 'fixture:no-history'
        with self.assertRaisesRegex(ValueError, '缺少核验历史'):
            jira_watermark.prepare(self.base, 'TAP-123', observed)
        self.assertNotIn('native_request', jira_watermark.status(self.base, self.task))
        self.assertEqual('verified', jira_watermark.complete(self.base, 'TAP-123', 'unknown',
            self.snapshot(record['expected_fields']))['outcome'])

    def test_old_verified_preserves_success_when_new_read_is_invalid(self):
        record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        jira_watermark.complete(self.base, 'TAP-123', 'unknown', self.snapshot(record['expected_fields']))
        state = jira_watermark.load_state(self.base, self.task)
        original_ref = state['watermark'].pop('verified_ref')
        task_store._write_json_atomic(jira_watermark.state_path(self.base, self.task), state)
        invalid = self.snapshot(record['expected_fields'])
        invalid['issue']['fields']['issuetype']['id'] = '99999'
        with self.assertRaisesRegex(ValueError, '类型'):
            jira_watermark.complete(self.base, 'TAP-123', 'unknown', invalid)
        after = jira_watermark.status(self.base, self.task)
        self.assertEqual('unknown', after['outcome'])
        self.assertEqual(original_ref, after['verified_ref'])

    def test_verified_legacy_routes_to_prepare_new_markers(self):
        from workflow import external_sync
        rules = jira_watermark.config(self.base)
        legacy_rules = dict(rules, schema_version=1)
        legacy_rules.pop('marker_fields')
        with mock.patch.object(jira_watermark, 'config', return_value=legacy_rules):
            record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        jira_watermark.complete(self.base, 'TAP-123', 'unknown', self.snapshot({'customfield_10421': record['version']}))
        self.task = task_store.read_task(self.base)
        view = external_sync.actions(self.base, self.task)
        self.assertEqual('prepare', view['takeover']['markers']['command']['action'])

    def test_completed_missing_markers_do_not_offer_prepare(self):
        from workflow import external_sync
        self.task.update(stage='completed', outcome='completed')
        save_station_task(self.base, self.task, ownership=False)
        view = external_sync.actions(self.base, self.task)
        self.assertIsNone(view['takeover']['next_step'])
        self.assertNotIn('command', view['takeover']['markers'])
        action = next(row for row in view['sync_actions'] if row['id'] == 'agenticops_version')
        self.assertEqual('manual_handoff', action['next_action'])
        self.assertNotIn('command', action)

    def test_terminal_readback_confirms_only_original_four_fields(self):
        record = jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        self.task.update(stage='completed', outcome='completed')
        save_station_task(self.base, self.task, ownership=False)
        with self.assertRaises(ValueError):
            jira_watermark.prepare(self.base, 'TAP-123', self.snapshot())
        result = jira_watermark.complete(self.base, 'TAP-123', 'unknown', self.snapshot(record['expected_fields']))
        self.assertEqual('verified', result['outcome'])

if __name__ == "__main__":
    unittest.main()

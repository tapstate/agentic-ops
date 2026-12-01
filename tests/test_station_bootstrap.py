#!/usr/bin/env python3
"""同版本工位生成/清理合同，同时验证安装产物而非只验证源码。"""
import argparse
import json
import multiprocessing
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

parser = argparse.ArgumentParser()
parser.add_argument('--product-root', default=str(Path(__file__).resolve().parent.parent))
options, remaining = parser.parse_known_args()
ROOT = Path(options.product_root).resolve()
sys.path.insert(0, str(ROOT))
from bootstrap import station_registry as registry
from bootstrap.station_paths import StationDirectory
from workflow import task_store, station_operation, git_refs


class LifecycleCleanTreeTests(unittest.TestCase):
    def check_tree(self, root):
        return subprocess.run(['bash', '-c',
            'set -euo pipefail; source "$1"; lifecycle_require_clean_tree "$2" fixture',
            'bash', str(ROOT / 'bootstrap/lifecycle-common.sh'), str(root)],
            capture_output=True, text=True)

    def test_git_status_failure_never_proves_clean_tree(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result = self.check_tree(root)
            self.assertNotEqual(0, result.returncode)
            self.assertIn('无法核验', result.stderr)
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            index = root / '.git/index'
            index.write_bytes(b'broken index')
            result = self.check_tree(root)
            self.assertNotEqual(0, result.returncode)
            self.assertIn('无法核验', result.stderr)
            self.assertEqual(b'broken index', index.read_bytes())

    def test_clean_tree_checks_hidden_untracked_and_tracked_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            def git(*args):
                subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True)
            git('init', '-q')
            self.assertEqual(0, self.check_tree(root).returncode)
            git('config', 'status.showUntrackedFiles', 'no')
            user_file = root / 'user-file'
            user_file.write_text('preserve')
            self.assertNotEqual(0, self.check_tree(root).returncode)
            git('add', 'user-file')
            git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                'commit', '-qm', 'fixture')
            self.assertEqual(0, self.check_tree(root).returncode)
            user_file.write_text('modified')
            self.assertNotEqual(0, self.check_tree(root).returncode)
            self.assertEqual('modified', user_file.read_text())


class StationBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='ao logs ')
        self.station = Path(self.temporary.name) / 'station'
        self.init()

    def tearDown(self):
        # Remove only this fixture's registry entry, including failed-cleanup cases.
        registry.unregister(ROOT, self.station)
        self.temporary.cleanup()

    def init(self, *args, success=True, project='tapdata'):
        project_args = [] if project is None else ['--project', project]
        result = subprocess.run(['bash', str(ROOT / 'bootstrap/station-init.sh'),
            '--station', str(self.station), '--agent', 'codex', '--source-pool', str(self.station.parent / 'pool'), *project_args, *args],
            env={**os.environ, 'AGENTIC_OPS_HOME': str(ROOT)}, capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result

    def render(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'bootstrap/render.py'),
            '--install-home', str(ROOT), '--station', str(self.station), *args],
            capture_output=True, text=True)

    def test_doctor_version_drift_has_actionable_diagnostic_without_usage(self):
        import shlex
        init_path = self.station / '.agenticops/init.json'
        init = json.loads(init_path.read_text())
        init['product_ref'] = '0' * 40
        init_path.write_text(json.dumps(init))
        before = init_path.read_bytes()
        result = self.render('--check')
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        self.assertIn('[AgenticOps][检查][失败]', result.stderr)
        self.assertIn('station repair --station ' + shlex.quote(str(self.station.resolve())), result.stderr)
        self.assertNotIn('usage:', result.stderr)
        self.assertNotIn('[完成]', result.stdout)
        self.assertEqual(before, init_path.read_bytes())

    def test_repair_has_one_final_summary_and_doctor_reports_bound_context(self):
        result = subprocess.run([str(ROOT / 'agenticops'), 'station', 'repair',
            '--station', str(self.station)], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual(1, result.stdout.count('[完成]'))
        self.assertIn('[AgenticOps][修复][进行]', result.stderr)
        self.assertNotIn('接线已刷新', result.stdout)
        checked = self.render('--check')
        self.assertEqual(0, checked.returncode, checked.stdout + checked.stderr)
        self.assertIn('[AgenticOps][检查][完成]', checked.stdout)
        self.assertIn('  项目：tapdata', checked.stdout)

    def test_quiet_runtime_failure_keeps_diagnostic_and_argument_errors_keep_usage(self):
        binding = self.station / '.agenticops/station.json'
        original = binding.read_bytes()
        binding.write_text('{broken')
        result = self.render('--refresh', '--quiet')
        self.assertEqual(2, result.returncode)
        self.assertIn('[AgenticOps][产品租约][失败]', result.stderr)
        self.assertNotIn('usage:', result.stderr)
        self.assertNotIn('[完成]', result.stdout)
        self.assertEqual('{broken', binding.read_text())
        binding.write_bytes(original)
        invalid = self.render('--unknown')
        self.assertEqual(2, invalid.returncode)
        self.assertIn('usage:', invalid.stderr)

    def test_init_summary_keeps_actionable_warning_and_failure(self):
        binding = self.station / '.agenticops/station.json'
        document = json.loads(binding.read_text())
        document.pop('branch_identity', None)
        binding.write_text(json.dumps(document))
        # 确定性模拟未设置 Git 身份，不依赖测试机器的全局配置。
        with mock.patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': os.devnull,
                                         'GIT_CONFIG_NOSYSTEM': '1'}):
            result = self.init()
        self.assertEqual(1, result.stdout.count('[AgenticOps][初始化][完成]'))
        self.assertNotIn('接线已刷新', result.stdout)
        self.assertNotIn('[进行]', result.stdout)
        self.assertIn('[AgenticOps][初始化][警告]', result.stderr)
        self.assertIn('git_name', result.stderr)
        result = self.init(project='missing-project', success=False)
        self.assertNotIn('[完成]', result.stdout)
        self.assertIn('missing-project', result.stderr)
        self.assertIn('[AgenticOps][初始化][失败] 检查工位条件', result.stderr)
        self.assertFalse((ROOT / '.local/lifecycle.lock').exists())

    def test_station_status_is_read_only_for_idle_and_active_tasks(self):
        command = [str(self.station / 'agenticops'), 'station', 'status', '--json']
        def query():
            before = {str(p): p.read_bytes() for p in (self.station / '.agenticops').rglob('*') if p.is_file()}
            registered = registry.registry_path(ROOT).read_bytes()
            result = subprocess.run(command, cwd=self.station, capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(before, {str(p): p.read_bytes() for p in (self.station / '.agenticops').rglob('*') if p.is_file()})
            self.assertEqual(registered, registry.registry_path(ROOT).read_bytes())
            self.assertNotIn('private-fact-marker', result.stdout)
            return json.loads(result.stdout)
        info = query()
        self.assertEqual(str(ROOT), info['product_root'])
        self.assertEqual(str(self.station.resolve()), info['station'])
        self.assertTrue(info['product_version'])
        self.assertEqual('tapdata', info['project'])
        self.assertTrue(info['registered'])
        self.assertIsNone(info['task'])
        self.assertTrue(info['available_for_takeover'])
        human = subprocess.run([*command[:-1], '--disk-usage'], cwd=self.station,
                               capture_output=True, text=True, check=True)
        self.assertIn('无（空闲）', human.stdout)
        self.assertIn('状态代际', human.stdout)
        self.assertIn('shared_source_pool', human.stdout)
        listing = subprocess.run([str(self.station / 'agenticops'), 'station', 'list', '--json'],
                                 cwd=self.station, capture_output=True, text=True, check=True)
        self.assertIn(info, json.loads(listing.stdout))
        from workflow import execution
        with mock.patch.dict(os.environ, {execution.SESSION_ENV: 'b' * 32}):
            with task_store.task_state_lock(self.station, ownership=False):
                pass
            self.assertTrue(query()['available_for_takeover'])
            with mock.patch.dict(os.environ, {execution.SESSION_ENV: 'c' * 32}):
                claimed = query()
                self.assertTrue(claimed['claimed_by_other_session'])
                self.assertFalse(claimed['available_for_takeover'])
            with task_store.task_state_lock(self.station, ownership=False, refresh_activity=False):
                execution.release(self.station, 'b' * 32)
        operation = station_operation.begin(self.station, 'takeover', 'op-select-station', 0, {'issue_key': 'TAP-123'})
        busy = query()
        self.assertFalse(busy['available_for_takeover'])
        self.assertEqual(operation['operation_id'], busy['pending_operation']['operation_id'])
        station_operation.finish(self.station, operation)
        self.assertTrue(query()['available_for_takeover'])
        task_store.compare_and_set(self.station, 0, {'issue_key': 'TAP-123', 'run_id': 'run-test',
            'task_class': 'technical_task', 'stage': 'waiting_takeover', 'outcome': 'in_progress',
            'facts': {'private': 'private-fact-marker'}, 'history': [], 'pending': None,
            'engineering_baseline': {'status': 'resolving'}, 'task_repositories': {},
            'terminal_proof': None, 'archive_ref': None})
        self.assertEqual({'issue_key': 'TAP-123', 'run_id': 'run-test', 'status': 'in_progress',
                          'stage': 'waiting_takeover'}, query()['task'])

    def test_station_status_rejects_invalid_origin_before_reading_task(self):
        init_path = self.station / '.agenticops/init.json'
        init = json.loads(init_path.read_text())
        init['station_state_epoch'] = True
        init_path.write_text(json.dumps(init))
        state = self.station / '.agenticops/current-task.json'
        state.write_text('invalid old state')
        result = subprocess.run([str(self.station / 'agenticops'), 'station', 'status'],
                                cwd=self.station, capture_output=True, text=True)
        self.assertEqual(2, result.returncode)
        self.assertIn('代际', result.stderr)
        self.assertEqual('invalid old state', state.read_text())

    def test_purge_requires_explicit_task_cleanup(self):
        task_store.compare_and_set(self.station, 0, {'issue_key': 'TAP-123', 'run_id': 'run-test',
            'task_class': 'technical_task', 'stage': 'waiting_takeover', 'outcome': 'in_progress',
            'facts': {}, 'history': [], 'pending': None, 'engineering_baseline': {'status': 'resolving'},
            'task_repositories': {}, 'terminal_proof': None, 'archive_ref': None})
        (self.station / 'config/service').write_text('reusable')
        (self.station / 'runtime/unknown').write_text('disposable runtime output')
        (self.station / 'source/notes').write_text('source')
        args = argparse.Namespace(station=str(self.station), all=False, yes=True, lifecycle_held=False)
        with self.assertRaisesRegex(ValueError, '工位仍有任务'):
            registry.command_detach(args, ROOT, purge=True)
        self.assertTrue((self.station / 'source/notes').exists())
        self.assertTrue((self.station / 'runtime/unknown').exists())
        from workflow import station_cleanup, station_resources
        plan = station_cleanup.plan(self.station)
        request = {'scope': 'task', 'expected_plan_digest': plan['digest'], 'materials': 'discard', 'decision_ref': '明确放弃本地成果并清理任务', 'progress_correction': '本轮成果放弃，仅保留方案'}
        with mock.patch.object(station_resources, 'cleanup_declared', return_value=[]):
            result = station_cleanup.execute(self.station, 'TAP-123', 'run-test', 1, 'op-purge-preceding-clean', request)
        self.assertTrue(result['cleanup_result']['complete'], result)
        with self.assertRaisesRegex(ValueError, '成果更正尚未回读'):
            registry.command_detach(args, ROOT, purge=True)
        candidate = result['cleanup_result']['progress_correction']
        station_cleanup.correction_readback(self.station, result['operation_id'], {
            'site': candidate['site'], 'issue_key': 'TAP-123', 'body': candidate['body'],
            'comment_id': '123', 'source_ref': 'fixture:jira/comment/123'})
        registry.command_detach(args, ROOT, purge=True)
        self.assertFalse((self.station / '.agenticops/station.json').exists())
        self.assertEqual('reusable', (self.station / 'config/service').read_text())
        self.assertEqual([], list((self.station / 'source').iterdir()))
        self.assertEqual([], list((self.station / 'runtime').iterdir()))

    def test_generate_purge_generate(self):
        before = json.loads((self.station / '.agenticops/station.json').read_text())
        self.assertEqual(before['schema_version'], 4)
        self.assertEqual(before['source_pool'], str((self.station.parent / 'pool').resolve()))
        self.assertNotIn('repository_pool', before)
        for name in ('config', 'source', 'runtime'):
            self.assertTrue((self.station / name).is_dir())
        self.assertFalse((self.station / 'archive').exists())
        for name in ('tasks', 'tasks.lock', 'worktrees'):
            self.assertFalse((self.station / '.agenticops' / name).exists())
        registry.detach(ROOT, self.station, purge=True)
        self.assertFalse((self.station / '.agenticops').exists())
        self.assertFalse((self.station / 'agenticops').exists())
        self.init()
        after = json.loads((self.station / '.agenticops/station.json').read_text())
        self.assertNotEqual(before['station_id'], after['station_id'])
        self.assertIsNone(task_store.read_current(self.station)['current'])

    def test_wiki_is_prepared_only_by_explicit_repair_option(self):
        with mock.patch.object(registry.project_rules, 'load_profile', return_value={'wiki_repository': 'tapstate/wiki'}), \
                mock.patch.object(registry.shared_repositories, 'run', return_value={
                    'repository': 'tapstate/wiki', 'path': '/tmp/wiki'}) as prepared:
            result = registry.ensure_wiki(ROOT, self.station)
        self.assertEqual(result['repository'], 'tapstate/wiki')
        prepared.assert_called_once_with(ROOT, 'tapstate/wiki', 'ensure', str((self.station.parent / 'pool').resolve()))

    def test_repair_all_prepares_a_shared_wiki_once(self):
        other = self.station.parent / 'other'
        (other / '.agenticops').mkdir(parents=True)
        (other / '.agenticops/station.json').write_text((self.station / '.agenticops/station.json').read_text())
        args = type('Args', (), {'station': None, 'all': True, 'ensure_wiki': True, 'yes': True})()
        with mock.patch.object(registry, 'select_targets', return_value=[self.station, other]), \
                mock.patch.object(registry, 'require_tracked'), \
                mock.patch.object(registry, 'show_targets'), \
                mock.patch.object(registry, 'confirm'), \
                mock.patch.object(registry, 'refresh'), \
                mock.patch.object(registry, 'wiki_repository', return_value='tapstate/wiki'), \
                mock.patch.object(registry.shared_repositories, 'run', return_value={
                    'repository': 'tapstate/wiki', 'path': '/tmp/wiki'}) as prepared:
            registry.command_refresh(args, ROOT, 'repair')
        prepared.assert_called_once_with(ROOT, 'tapstate/wiki', 'ensure', str((self.station.parent / 'pool').resolve()))

    def test_preserve_materials_requires_explicit_reuse(self):
        (self.station / 'archive').mkdir()
        for name in ('config', 'source', 'archive'):
            (self.station / name / 'sentinel').write_text(name)
        jira = self.station / 'config/jira/rest-auth.json'
        jira.parent.mkdir()
        jira.write_text('private-fixture')
        registry.detach(ROOT, self.station, purge=True)
        self.init(success=False)
        self.init('--reuse-materials')
        for name in ('source', 'archive'):
            self.assertEqual((self.station / name / 'sentinel').read_text(), name)
        self.assertEqual((self.station / 'config/sentinel').read_text(), 'config')
        self.assertEqual(jira.read_text(), 'private-fixture')
        self.assertFalse((self.station / 'config/backups').exists())
        self.assertFalse((self.station / 'config/environments').exists())

    def make_cached_repository(self):
        repository = self.station / 'source/example/repository'
        repository.mkdir(parents=True)
        for command in (['git', 'init', str(repository)],
                        ['git', '-C', str(repository), 'remote', 'add', 'origin', str(repository)],
                        ['git', '-C', str(repository), '-c', 'user.name=Fixture',
                         '-c', 'user.email=fixture@example.invalid', 'commit', '--allow-empty', '-m', 'fixture']):
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        return repository

    def snapshot(self, repository):
        return git_refs.snapshot(repository,
            cache_file=self.station / '.agenticops/git-ref-cache-v2.json',
            cache_root=self.station, refresh='always')

    def test_real_cache_purge_and_rebuild_preserves_materials(self):
        repository = self.make_cached_repository()
        before = subprocess.check_output(['git', '-C', str(repository), 'rev-parse', 'HEAD'])
        result = self.snapshot(repository)
        self.assertTrue(result['scopes']['heads']['refs'])
        for name in ('git-ref-cache-v2.json', 'git-ref-cache-v2.json.lock'):
            self.assertTrue((self.station / '.agenticops' / name).is_file())
        registry.detach(ROOT, self.station, purge=True)
        self.assertFalse((self.station / '.agenticops').exists())
        self.init('--reuse-materials')
        for name in ('git-ref-cache-v2.json', 'git-ref-cache-v2.json.lock'):
            self.assertFalse((self.station / '.agenticops' / name).exists())
        self.assertEqual(subprocess.check_output(['git', '-C', str(repository), 'rev-parse', 'HEAD']), before)
        self.assertIsNone(task_store.read_current(self.station)['current'])
        self.assertTrue(self.snapshot(repository)['scopes']['heads']['refs'])

    def test_cache_refresh_cannot_recreate_state_after_purge(self):
        repository = self.make_cached_repository()
        original = git_refs._query
        context = multiprocessing.get_context('fork')
        entered = context.Event()
        completed = context.Event()
        def purge():
            entered.set()
            registry.detach(ROOT, self.station, purge=True)
            completed.set()
        process = context.Process(target=purge)
        def purge_during_remote_query(*args):
            process.start()
            self.assertTrue(entered.wait(5))
            # A correct implementation keeps purge behind the in-flight writer.
            self.assertFalse(completed.wait(.3), 'Purge completed while a cache writer was active')
            return original(*args)
        try:
            with mock.patch.object(git_refs, '_query', side_effect=purge_during_remote_query):
                self.snapshot(repository)
        finally:
            process.join(5)
            if process.is_alive():
                process.terminate()
                process.join(5)
        self.assertEqual(process.exitcode, 0)
        self.assertTrue(completed.is_set())
        self.assertFalse((self.station / '.agenticops').exists(),
                         'An in-flight cache refresh recreated state after successful purge')

    def test_pending_jira_coordination_prevents_losing_receipt_on_detach(self):
        from workflow import jira_coordination, project_rules
        site = project_rules.load_profile(station=self.station)['jira']['site'].rstrip('/')
        from workflow import execution
        packet = {'format': jira_coordination.MARKER, 'site': site, 'issue_id': '123', 'issue_key': 'TAP-123',
            'station_id': 'a'*32, 'session_id': execution.session_id(), 'executor': 'fixture',
            'claim_id': 'claim-before-purge', 'update_id': 'update-before-purge', 'active': True,
            'supersedes': [], 'decision_ref': '', 'conflict_check_ref': ''}
        jira_coordination.save(self.station, {'entries': {'claim-before-purge': {
            'packet': packet, 'comment_id': '', 'pending': True, 'actor': execution.session_id(), 'before': None}}, 'proof': None})
        with self.assertRaisesRegex(ValueError, 'Jira 协调'):
            registry.detach(ROOT, self.station, purge=True)
        self.assertTrue(jira_coordination.pending(self.station))
        snapshot = {'source_ref': 'fixture:jira', 'observations': [{'claim_id': 'claim-before-purge',
            'site': site, 'issue_id': '123', 'source_ref': 'fixture:jira-readback',
            'confirmed_not_applied': True, 'not_applied_ref': 'fixture:never-sent'}]}
        jira_coordination.retire(self.station, snapshot, 'user:retire', 'old:stopped')
        registry.detach(ROOT, self.station, purge=True)
        self.assertFalse((self.station / '.agenticops/station.json').exists())

    def test_purge_removes_empty_operation_data_before_reinitialization(self):
        (self.station / '.agenticops/operation-data').mkdir()
        registry.detach(ROOT, self.station, purge=True)
        self.assertFalse((self.station / '.agenticops').exists())
        self.init()
        self.assertEqual(0, self.render('--check').returncode)

    def test_active_task_and_pending_operation_prevent_detach(self):
        state = self.station / '.agenticops/current-task.json'
        original = state.read_bytes()
        task_store.compare_and_set(self.station, 0, {'issue_key': 'TAP-123', 'run_id': 'run-test',
            'task_class': 'technical_task', 'stage': 'waiting_takeover', 'outcome': 'in_progress',
            'facts': {}, 'history': [], 'pending': None, 'engineering_baseline': {'status': 'resolving'},
            'task_repositories': {}, 'terminal_proof': None, 'archive_ref': None})
        with self.assertRaisesRegex(ValueError, '任务占用'):
            registry.detach(ROOT, self.station, purge=True)
        state.write_bytes(original)
        station_config = self.station / '.agenticops/station.json'
        document = json.loads(station_config.read_text())
        document['branch_identity'] = {
            'schema_version': 1,
            'git_name': 'Fixture',
            'source': 'git_global_user_name',
        }
        station_config.write_text(json.dumps(document))
        operation = station_operation.begin(self.station, 'takeover', 'op-bootstrap-pending', 0, {'issue_key': 'TAP-123'})
        operation['status'] = 'failed'
        station_operation.save(self.station, operation)
        with self.assertRaisesRegex(ValueError, '未完成操作'):
            registry.detach(ROOT, self.station, purge=True)
        self.assertTrue((self.station / 'agenticops').exists())

    def test_unknown_state_and_runtime_are_not_deleted(self):
        unknown = self.station / '.agenticops/unknown'
        unknown.write_text('keep')
        runtime = self.station / 'runtime/unknown'
        runtime.write_text('keep')
        registry.detach(ROOT, self.station, purge=True)
        self.assertEqual(unknown.read_text(), 'keep')
        self.assertEqual(runtime.read_text(), 'keep')
        self.assertFalse((self.station / '.agenticops/station.json').exists())

    def test_purge_preserves_unreferenced_operation_material(self):
        folder = self.station / '.agenticops/operation-data'; folder.mkdir()
        note = folder / 'user-note.json'; note.write_text('not managed JSON')
        args = argparse.Namespace(station=str(self.station), all=False, yes=True, lifecycle_held=False, clear_config=[])
        registry.command_detach(args, ROOT, purge=True)
        self.assertEqual('not managed JSON', note.read_text())
        self.assertFalse((self.station / '.agenticops/station.json').exists())

    def test_reuse_never_adopts_nonempty_runtime_or_symlink(self):
        registry.detach(ROOT, self.station, purge=True)
        (self.station / 'runtime/sentinel').write_text('keep')
        self.init('--reuse-materials', success=False)
        self.assertEqual((self.station / 'runtime/sentinel').read_text(), 'keep')
        (self.station / 'runtime/sentinel').unlink()
        (self.station / 'source').rmdir()
        outside = Path(self.temporary.name) / 'outside-source'
        outside.mkdir()
        (outside / 'sentinel').write_text('keep')
        (self.station / 'source').symlink_to(outside, target_is_directory=True)
        self.init('--reuse-materials', success=False)
        self.assertEqual((outside / 'sentinel').read_text(), 'keep')

    def test_feature_wiring_refresh_preserves_legacy_state_and_purge_still_rejects(self):
        state = self.station / '.agenticops'
        init = state / 'init.json'
        document = json.loads(init.read_text())
        document['station_state_epoch'] = 2
        init.write_text(json.dumps(document))
        old = state / 'tasks'
        old.mkdir()
        sentinel = old / 'index.json'
        sentinel.write_text('old-format')
        before = task_store.current_path(self.station).read_bytes()
        with self.assertRaisesRegex(ValueError, '受控解绑并重建'):
            registry.detach(ROOT, self.station, purge=True)
        result = subprocess.run([sys.executable, str(ROOT / 'bootstrap/render.py'),
            '--install-home', str(ROOT), '--station', str(self.station), '--refresh'],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(init.read_text())['station_state_epoch'], 2)
        self.assertEqual(task_store.current_path(self.station).read_bytes(), before)
        self.assertEqual(sentinel.read_text(), 'old-format')
        with self.assertRaisesRegex(ValueError, '受控解绑并重建'):
            task_store.read_current(self.station)

    def test_unknown_unbound_state_prevents_generation(self):
        registry.detach(ROOT, self.station, purge=True)
        state = self.station / '.agenticops'
        state.mkdir()
        (state / 'unknown.json').write_text('unknown')
        self.init('--reuse-materials', success=False)
        self.assertEqual((state / 'unknown.json').read_text(), 'unknown')
        self.assertFalse((state / 'station.json').exists())

    def test_prune_does_not_unregister_an_unknown_state_directory(self):
        state = self.station / '.agenticops'
        (state / 'station.json').unlink()
        (state / 'unknown.json').write_text('keep')
        args = type('Args', (), {'station': str(self.station), 'all': False, 'yes': True})()
        registry.command_prune(args, ROOT)
        self.assertIn(str(self.station.resolve()), registry.load_registry(ROOT))
        self.assertEqual((state / 'unknown.json').read_text(), 'keep')

    def test_station_init_registers_before_render_under_the_lifecycle_lock(self):
        script = (ROOT / 'bootstrap/station-init.sh').read_text()
        self.assertLess(script.index('lifecycle_acquire_lock'), script.index('--resolve-project'))
        self.assertLess(script.index('--resolve-project'), script.index('register --station'))
        self.assertLess(script.index('register --station'), script.rindex('bootstrap/render.py'))

    def station_bytes(self):
        return {p.relative_to(self.station).as_posix(): p.read_bytes()
                for p in self.station.rglob('*') if p.is_file() and not p.is_symlink()}

    def test_existing_project_is_reused_and_conflicting_project_is_readonly(self):
        task_store.write_task(self.station, {'issue_key': 'TAP-123', 'run_id': 'run-project-binding',
            'task_class': 'technical_task', 'stage': 'task_intake', 'outcome': 'in_progress',
            'facts': {}, 'history': [], 'pending': None, 'engineering_baseline': {'status': 'resolving'},
            'task_repositories': {}, 'terminal_proof': None, 'archive_ref': None})
        current = self.station / '.agenticops/current-task.json'
        before_current = current.read_bytes()
        station_id = json.loads((self.station / '.agenticops/station.json').read_text())['station_id']
        self.init(project=None)
        self.assertEqual(before_current, current.read_bytes())
        self.assertEqual(station_id, json.loads((self.station / '.agenticops/station.json').read_text())['station_id'])
        before = self.station_bytes()
        registered = registry.registry_path(ROOT).read_bytes()
        result = self.init(project='other', success=False)
        self.assertIn('已绑定项目 tapdata', result.stderr)
        self.assertEqual(before, self.station_bytes())
        self.assertEqual(registered, registry.registry_path(ROOT).read_bytes())
        for mode in ([], ['--refresh'], ['--check']):
            result = subprocess.run([sys.executable, str(ROOT / 'bootstrap/render.py'),
                '--install-home', str(ROOT), '--station', str(self.station), '--project', 'other', *mode],
                capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('已绑定项目 tapdata', result.stderr)
            self.assertEqual(before, self.station_bytes())

    def test_new_station_requires_project_before_registration_or_creation(self):
        original = self.station
        self.station = original.parent / 'new-station'
        try:
            registered = registry.registry_path(ROOT).read_bytes()
            for project, message in ((None, '首次初始化'), ('', '项目 ID'), ('missing-project', '未安装项目')):
                result = self.init(project=project, success=False)
                self.assertIn(message, result.stderr)
                self.assertFalse(self.station.exists())
                self.assertEqual(registered, registry.registry_path(ROOT).read_bytes())
                project_args = [] if project is None else ['--project', project]
                result = subprocess.run([sys.executable, str(ROOT / 'bootstrap/render.py'),
                    '--install-home', str(ROOT), '--station', str(self.station), *project_args],
                    capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertFalse(self.station.exists())
        finally:
            self.station = original

    def test_non_tapdata_binding_is_reused_without_default(self):
        product = self.station.parent / 'product'
        for name in ('bootstrap', 'contracts', 'workflow', 'adapters', 'skills', 'policies'):
            shutil.copytree(ROOT / name, product / name)
        (product / 'projects/demo').mkdir(parents=True)
        (product / 'projects/other').mkdir()
        target = self.station.parent / 'demo-station'
        command = [sys.executable, str(product / 'bootstrap/render.py'), '--install-home', str(product),
                   '--station', str(target), '--source-pool', str(self.station.parent / 'pool'), '--agent', 'codex']
        result = subprocess.run(command + ['--project', 'demo'], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        before = json.loads((target / '.agenticops/station.json').read_text())
        for mode in ([], ['--refresh'], ['--check']):
            result = subprocess.run(command + mode, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(before, json.loads((target / '.agenticops/station.json').read_text()))
        result = subprocess.run(command + ['--project', 'other'], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('已绑定项目 demo', result.stderr)
        self.assertEqual(before, json.loads((target / '.agenticops/station.json').read_text()))

    def test_state_replacement_after_preflight_is_rejected(self):
        outside = Path(self.temporary.name) / 'outside'
        outside.mkdir()
        sentinel = outside / 'current-task.json'
        sentinel.write_text('outside')
        original = registry.detach_preflight
        def replace(*args, **kwargs):
            result = original(*args, **kwargs)
            state = self.station / '.agenticops'
            state.rename(self.station / '.held')
            state.symlink_to(outside, target_is_directory=True)
            return result
        with mock.patch.object(registry, 'detach_preflight', side_effect=replace):
            with self.assertRaises(ValueError):
                registry.detach(ROOT, self.station, purge=True)
        self.assertEqual(sentinel.read_text(), 'outside')

    def test_purge_holds_lock_until_binding_removed(self):
        marker = Path(self.temporary.name) / 'entered'
        def writer():
            marker.write_text('started')
            try:
                with task_store.task_state_lock(self.station):
                    raise SystemExit(8)
            except ValueError:
                raise SystemExit(0)
        process = multiprocessing.get_context('fork').Process(target=writer)
        original = registry.detach_preflight
        def check(*args, **kwargs):
            result = original(*args, **kwargs)
            process.start()
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(marker.exists())
            time.sleep(.05)
            self.assertTrue(process.is_alive())
            return result
        with mock.patch.object(registry, 'detach_preflight', side_effect=check):
            registry.detach(ROOT, self.station, purge=True)
        process.join(5)
        self.assertEqual(process.exitcode, 0)
        self.assertFalse((self.station / '.agenticops').exists())


if __name__ == '__main__':
    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)

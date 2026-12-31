#!/usr/bin/env python3
"""单工位顺序复用、归档不可变与失败占用的真实 Git 回归。"""
import json
from datetime import datetime, timezone
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from workflow import archive_store, authorization, task_checks, engineering_baseline as baseline, station, station_archive, station_operation, task_store
from internal.tests.timing import TimedTestRunner


class StationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ws = self.root / "ws"
        self.product = self.root / "product"
        shutil.copytree(ROOT / "projects", self.product / "projects")
        # 保留旧 technical_task/旧请求生命周期回归；类型分流另用生产 Profile 验证。
        profile_path = self.product / "projects/tapdata/profile.json"
        legacy_profile = json.loads(profile_path.read_text())
        legacy_profile["jira"].pop("routing", None)
        profile_path.write_text(json.dumps(legacy_profile))
        # 普通任务夹具不启用外部环境；Docker 专项用例另行声明并模拟驱动。
        cleanup_path = self.product / 'projects/tapdata/station-clean.json'
        cleanup = json.loads(cleanup_path.read_text())
        cleanup['resources'] = []
        cleanup_path.write_text(json.dumps(cleanup))
        shutil.copytree(ROOT / "contracts", self.product / "contracts")
        shutil.copytree(ROOT / "policies", self.product / "policies")
        (self.ws / ".agenticops").mkdir(parents=True)
        for name in ("source", "config", "runtime", "archive"):
            (self.ws / name).mkdir()
        self.write(self.ws / ".agenticops/station.json", {"schema_version": 4, "product_root": str(self.product), "source_pool": str(self.root / "pool"), "project": "tapdata", "agents": ["codex"], "station_id": "a" * 32, "branch_identity": {"schema_version": 1, "git_name": "Test", "source": "git_global_user_name"}})
        epoch = json.loads((self.product / "contracts/station-state-compatibility.json").read_text())["station_state_epoch"]
        self.write(self.ws / ".agenticops/init.json", {"station_state_epoch": epoch, "cleanup": json.loads((self.product / "policies/station-clean.json").read_text())})
        task_store.initialize_current(self.ws)
        from station_fixture import prepared_ownership_fixture, source_product
        source_product(self.product)
        self.ownership_barrier = mock.patch('workflow.station_takeover.publication_ready', side_effect=prepared_ownership_fixture)
        self.ownership_barrier.start()
        self.addCleanup(self.ownership_barrier.stop)

    def prepare_engineering(self, count=1):
        """显式选择临时工程规模；不改正式项目、不共享可变仓库。"""
        profile_path = self.product / "projects/tapdata/profile.json"
        legacy_profile = json.loads(profile_path.read_text())
        legacy_profile["jira"].pop("routing", None)
        self.write(profile_path, legacy_profile)
        self.assertFalse(hasattr(self, "seed"), "工程夹具只能准备一次")
        self.seed = self.root / "seed"
        self.seed.mkdir()
        self.git(self.seed, "init", "-b", "develop")
        self.git(self.seed, "config", "user.email", "test@example.com")
        self.git(self.seed, "config", "user.name", "Test")
        (self.seed / "file.txt").write_text("baseline\n")
        self.git(self.seed, "add", ".")
        self.git(self.seed, "commit", "-m", "initial")
        self.git(self.seed, "branch", "main")
        self.remote = self.root / "remote.git"
        self.git(self.root, "clone", "--bare", str(self.seed), str(self.remote))
        catalog_path = self.product / "projects/tapdata/repositories.json"
        catalog = json.loads(catalog_path.read_text())
        for entry in catalog["repositories"].values():
            entry["origin"] = str(self.remote)
            entry["dev_branch"] = "develop"
        self.write(catalog_path, catalog)
        profile_path = self.product / "projects/tapdata/engineering-profiles.json"
        profiles = json.loads(profile_path.read_text())
        profile = profiles["profiles"]["full-application"]
        profile["repositories"] = profile["repositories"][:count]
        self.write(profile_path, profiles)
        self.request = {"issue_key": "TAP-123", "task_class": "technical_task", "version": "develop", "profile": "full-application",
                        "explicit_branches": {name: "develop" for name in profile["repositories"]}}

        from station_fixture import coordination_proof, ownership_snapshot
        self.request.setdefault("jira_snapshot", ownership_snapshot(self.ws))
        coordination_proof(self.ws, self.request["issue_key"])

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    def git(self, path, *args):
        result = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def takeover(self, operation="op-takeover-one"):
        if not hasattr(self, "seed"):
            self.prepare_engineering()
        from station_fixture import coordination_proof
        coordination_proof(self.ws, self.request["issue_key"])
        revision = task_store.read_current(self.ws)["revision"]
        station.takeover(self.ws, self.request, operation, revision)
        task = task_store.read_task(self.ws)
        return task

    def test_reference_refresh_follows_persisted_preflight_and_skips_replay(self):
        self.prepare_engineering()
        def refresh(base):
            self.assertIsNotNone(station_operation.read(base)['takeover_baseline'])
            self.assertIsNotNone(task_store.read_current(base)['current'])
            self.assertFalse((self.ws / 'source/tapdata/tapdata').exists())
        with mock.patch.object(station.source, 'refresh_shared_references', side_effect=refresh) as update:
            self.takeover()
            station.takeover(self.ws, self.request, 'op-takeover-one', 0)
            self.assertEqual(update.call_count, 1)

    def pre_takeover_timer(self, paused=False):
        from workflow import jira_worklog as log
        from types import SimpleNamespace
        import contextlib
        import io
        args = SimpleNamespace(action='start', dir=str(self.ws), issue_key='TAP-123',
            expected_run_id=None, segment_id='takeover-0001', category='takeover',
            summary='准备接管', snapshot=None, reason=None)
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(log, 'now', return_value='2026-11-07T10:00:00+00:00'):
            log.command(args)
        if paused:
            args.action = 'pause'
            with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(log, 'now', return_value='2026-11-07T10:00:15+00:00'):
                log.command(args)
        return log.load(self.ws, 'TAP-123')

    def test_takeover_keeps_active_timer_and_binds_original_record(self):
        from workflow import jira_worklog as log
        self.prepare_engineering()
        before = self.pre_takeover_timer()
        task = self.takeover()
        expected = dict(before, run_id=task['run_id'])
        self.assertEqual(expected, log.load(self.ws, 'TAP-123'))
        station.takeover(self.ws, self.request, 'op-takeover-one', 0)
        self.assertEqual(expected, log.load(self.ws, 'TAP-123'))
        self.assertTrue(task['source_prepared'])

    def test_paused_timer_recovers_after_current_written_before_attachment(self):
        from workflow import jira_worklog as log
        self.prepare_engineering()
        before = self.pre_takeover_timer(paused=True)
        with mock.patch.object(log, 'attach_takeover', side_effect=OSError('interrupted')):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                self.takeover()
        original = task_store.read_task(self.ws)
        self.assertEqual(before, log.load(self.ws, 'TAP-123'))
        station.takeover(self.ws, self.request, 'op-takeover-one', 0)
        self.assertEqual(original['run_id'], task_store.read_task(self.ws)['run_id'])
        self.assertEqual(dict(before, run_id=original['run_id']), log.load(self.ws, 'TAP-123'))
        self.assertEqual(15, log.load(self.ws, 'TAP-123')['segments']['takeover-0001']['seconds'])

    def test_timer_attachment_replay_after_save_does_not_reset_or_rebind(self):
        from workflow import jira_worklog as log
        self.prepare_engineering()
        before = self.pre_takeover_timer(paused=True)
        attach = log.attach_takeover
        def interrupted(base, task):
            attach(base, task)
            raise OSError('after attachment')
        with mock.patch.object(log, 'attach_takeover', side_effect=interrupted):
            with self.assertRaisesRegex(OSError, 'after attachment'):
                self.takeover()
        original = task_store.read_task(self.ws)
        station.takeover(self.ws, self.request, 'op-takeover-one', 0)
        self.assertEqual(dict(before, run_id=original['run_id']), log.load(self.ws, 'TAP-123'))

    def test_takeover_rejects_unknown_evidence_without_creating_operation(self):
        from workflow import jira_worklog as log
        self.prepare_engineering()
        self.pre_takeover_timer(paused=True)
        timer = log.state_path(self.ws, 'TAP-123')
        before = timer.read_bytes()
        unknown = timer.parent / 'unknown.json'
        unknown.write_text('unique evidence')
        with self.assertRaisesRegex(ValueError, '未知或其它任务证据'):
            self.takeover()
        self.assertIsNone(task_store.read_task(self.ws))
        self.assertIsNone(station_operation.read(self.ws))
        self.assertEqual(before, timer.read_bytes())
        self.assertEqual('unique evidence', unknown.read_text())

    def test_takeover_accepts_empty_real_evidence_directory(self):
        (self.ws / '.agenticops/evidence').mkdir()
        self.assertTrue(self.takeover()['source_prepared'])

    def test_reference_refresh_skips_invalid_revision_and_resumed_failure(self):
        self.prepare_engineering()
        with mock.patch.object(station.source, 'refresh_shared_references') as update:
            with self.assertRaisesRegex(ValueError, 'revision'):
                station.takeover(self.ws, self.request, 'op-takeover-one', 99)
            update.assert_not_called()
            with mock.patch.object(station.source, 'prepare_repositories', side_effect=ValueError('offline')):
                with self.assertRaisesRegex(ValueError, 'offline'):
                    station.takeover(self.ws, self.request, 'op-takeover-one', 0)
            station.takeover(self.ws, self.request, 'op-takeover-one', 0)
            self.assertEqual(update.call_count, 1)

    def test_takeover_does_not_require_obsolete_reset_branch(self):
        self.prepare_engineering()
        catalog_path = self.product / 'projects/tapdata/repositories.json'
        catalog = json.loads(catalog_path.read_text())
        catalog['repositories']['tapdata/tapdata']['dev_branch'] = 'obsolete-reset-only'
        self.write(catalog_path, catalog)
        task = self.takeover()
        self.assertTrue(task['source_prepared'])
        self.assertNotIn('reset_baseline', task)
        self.assertEqual(task['engineering_baseline']['repositories']['tapdata/tapdata']['commit_sha'],
                         self.git(self.ws / 'source/tapdata/tapdata', 'rev-parse', 'HEAD'))

    def rule_task(self, names=()):
        """规则测试直接构造合法状态；Git 行为由真实仓库测试负责。"""
        patcher = mock.patch.object(station.source, "git", side_effect=AssertionError("规则测试不得执行 Git"))
        git = patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(git.assert_not_called)
        engineering = {"status": "resolving"}
        if names:
            engineering = baseline.freeze(
                {"id": "rule-fixture", "revision": 1, "repositories": list(names)},
                {name: {"origin": "https://example.com/" + name + ".git"} for name in names},
                {name: {"verification": "verified", "ref_kind": "branch", "ref_name": "develop",
                        "commit_sha": "a" * 40, "resolution_source": "explicit_branch", "rule_version": "fixture"} for name in names},
                {"version": "develop"})
        task = {"issue_key": "TAP-123", "run_id": "run-abc12345", "task_class": "technical_task",
                "stage": "waiting_takeover", "outcome": "in_progress", "facts": {"station_contract": 3},
                "history": [], "pending": None, "engineering_baseline": engineering,
                "task_repositories": {}, "terminal_proof": None, "archive_ref": None}
        task_store.compare_and_set(self.ws, 0, task)
        return task_store.read_task(self.ws)

    def new_contract(self, task):
        task["facts"]["station_contract"] = 3
        task_store.write_task(self.ws, task)
        return task

    def execute(self, base, kind, issue, run, revision, operation, request):
        return station.execute(base, kind, issue, run, revision, operation, {})

    def test_takeover_full_engineering_and_idempotency(self):
        self.prepare_engineering(9)
        task = self.takeover()
        self.assertEqual(len(task["engineering_baseline"]["repositories"]), 9)
        self.assertTrue(task["source_prepared"])
        self.assertEqual(task["engineering_baseline"]["profile"]["id"], "full-application")
        self.assertEqual(task["stage"], "waiting_takeover")
        self.assertEqual(task["outcome"], "in_progress")
        self.assertIsNone(task["terminal_proof"])
        self.assertEqual(task["task_repositories"], {})
        self.assertEqual(list((self.ws / "runtime").iterdir()), [])
        self.assertFalse((self.ws / ".agenticops/authorization.json").exists())
        for name, entry in task["engineering_baseline"]["repositories"].items():
            path = self.ws / "source" / name
            self.assertTrue((path / ".git").is_dir())
            self.assertEqual(self.git(path, "rev-parse", "HEAD"), entry["commit_sha"])
            self.assertEqual((path / "file.txt").read_text(), "baseline\n")
        station.takeover(self.ws, self.request, "op-takeover-one", 0)
        self.assertEqual(task_store.read_task(self.ws)["run_id"], task["run_id"])
        with self.assertRaisesRegex(ValueError, "当前任务"):
            station.takeover(self.ws, self.request, "op-takeover-two", task["_revision"])


    def test_readiness_tracks_remote_advance_dirty_and_divergence(self):
        self.prepare_engineering(2)
        from workflow import station_source
        task = self.new_contract(self.takeover())
        untouched = self.other_repository_state()
        station.scope_change(self.ws, task["issue_key"], task["run_id"], task["_revision"], "op-ready-scope", "tapdata/tapdata", None, "develop", ["file.txt"], "unit")
        task = task_store.read_task(self.ws)
        with self.assertRaisesRegex(ValueError, "source-readiness"):
            station_source.require_readiness(self.ws, task)
        record = station_source.prepare_readiness(self.ws, task)
        self.assertEqual(station_source.require_readiness(self.ws, task), record["snapshot"]["digest"])
        path = self.ws / "source/tapdata/tapdata/file.txt"
        path.write_text("uncommitted")
        with self.assertRaisesRegex(ValueError, "未提交"):
            station_source.require_readiness(self.ws, task)
        path.write_text("baseline\n")
        (self.seed / "file.txt").write_text("upstream\n")
        self.git(self.seed, "commit", "-am", "upstream")
        self.git(self.seed, "push", str(self.remote), "develop")
        with self.assertRaisesRegex(ValueError, "远端引用变化"):
            station_source.require_readiness(self.ws, task)
        record = station_source.prepare_readiness(self.ws, task)
        with self.assertRaisesRegex(ValueError, "目标分支已推进"):
            station_source.require_readiness(self.ws, task)
        record.update(accepted_digest=record["snapshot"]["digest"], decision_ref="fixture:accept-old-base")
        task_store._write_json_atomic(self.ws / ".agenticops/evidence/source-readiness.json", record)
        self.assertEqual(station_source.require_readiness(self.ws, task), record["snapshot"]["digest"])
        self.git(self.seed, "checkout", "--orphan", "unrelated")
        self.git(self.seed, "commit", "-am", "different root")
        self.git(self.seed, "push", "--force", str(self.remote), "HEAD:develop")
        with self.assertRaisesRegex(ValueError, "分叉或回退"):
            station_source.prepare_readiness(self.ws, task)
        self.assertEqual(self.other_repository_state(), untouched)


    def test_scope_binding_and_existing_branch_rejected(self):
        task = self.takeover()
        with self.assertRaisesRegex(ValueError, "必须使用工位 git_name"):
            station.scope_change(self.ws, task["issue_key"], task["run_id"], task["_revision"], "op-scope-wrong", "tapdata/tapdata", "fix/test", "develop", ["file.txt"], "unit tests")
        station.scope_change(self.ws, task["issue_key"], task["run_id"], task["_revision"], "op-scope-one", "tapdata/tapdata", None, "develop", ["file.txt"], "unit tests")
        current = task_store.read_current(self.ws)["current"]
        self.assertNotIn("repositories", current)
        expected = "Test/" + task["run_id"]
        self.assertEqual(current["task_repositories"]["tapdata/tapdata"]["work_branch"], expected)
        self.assertEqual(self.git(self.ws / "source/tapdata/tapdata", "branch", "--show-current"), expected)


    def test_completion_requires_merged_head_and_quality(self):
        task = self.rule_task(("tapdata/tapdata",))
        observed = {"tapdata/tapdata": {"head": "b" * 40, "branch": "fix/x", "dirty": False}}
        patcher = mock.patch.object(station.source, "inspect", return_value=observed)
        patcher.start()
        self.addCleanup(patcher.stop)
        task["stage"] = "ci_validation"
        with mock.patch.object(task_checks, "check_advance", return_value=["质量检查未通过"]):
            with self.assertRaisesRegex(ValueError, "质量"):
                station.completion_proof(self.ws, task)
        task["task_repositories"]["tapdata/tapdata"] = baseline.task_repository(task["engineering_baseline"], "tapdata/tapdata", "fix/x", "develop", ["file.txt"], "test")
        with self.assertRaisesRegex(ValueError, "唯一有效合并"):
            station.completion_proof(self.ws, task)
        head = observed["tapdata/tapdata"]["head"]
        task["task_repositories"]["tapdata/tapdata"]["deliveries"] = [{"repository": "tapdata/tapdata", "pr": "123",
            "target_branch": "develop", "candidate_head": head, "pr_head": head,
            "merged_at": "2026-09-15T01:00:00Z", "merge_commit": head, "readback_ref": "fixture:merged-pr"}]
        with mock.patch.object(task_checks, "check_advance", return_value=[]):
            proof = station.completion_proof(self.ws, task)
        delivery = task["task_repositories"]["tapdata/tapdata"]["deliveries"][0]
        for field, value in (("candidate_head", "c" * 40), ("pr_head", "c" * 40),
                             ("target_branch", "main"), ("readback_ref", "")):
            with self.subTest(field=field):
                original = delivery[field]
                delivery[field] = value
                with mock.patch.object(task_checks, "check_advance", return_value=[]):
                    with self.assertRaisesRegex(ValueError, "合并事实"):
                        station.completion_proof(self.ws, task)
                delivery[field] = original
        self.assertNotEqual(task["task_repositories"]["tapdata/tapdata"].get("disposition"), "merged")
        self.assertEqual(proof["dispositions"]["tapdata/tapdata"], "merged")


    def test_explicit_continuation_preserves_historical_baseline(self):
        self.prepare_engineering()
        old = self.git(self.seed, "rev-parse", "HEAD")
        self.git(self.seed, "checkout", "-b", "fix/continued")
        (self.seed / "file.txt").write_text("previous work\n")
        self.git(self.seed, "add", ".")
        self.git(self.seed, "commit", "-m", "previous work")
        head = self.git(self.seed, "rev-parse", "HEAD")
        self.git(self.seed, "push", str(self.remote), "fix/continued")
        self.request["continuations"] = {"tapdata/tapdata": {"work_branch": "fix/continued", "baseline_sha": old, "expected_head": head}}
        task = self.takeover()
        entry = task["engineering_baseline"]["repositories"]["tapdata/tapdata"]
        self.assertEqual(entry["commit_sha"], old)
        self.assertEqual(entry["resolution_source"], "explicit_continuation")
        station.scope_change(self.ws, task["issue_key"], task["run_id"], task["_revision"], "op-scope-continue", "tapdata/tapdata", "fix/continued", "develop", ["file.txt"], "unit tests", head)
        self.assertEqual(self.git(self.ws / "source/tapdata/tapdata", "rev-parse", "HEAD"), head)
        current = task_store.read_task(self.ws)
        self.assertEqual(current["task_repositories"]["tapdata/tapdata"]["deliveries"], [])

    def test_discover_existing_draft_after_takeover_keeps_run_and_frozen_base(self):
        from workflow import station_source
        self.prepare_engineering()
        task = self.takeover()
        task["stage"] = "task_intake"
        task_store.write_task(self.ws, task)
        frozen = task["engineering_baseline"]
        branch = "developer/custom/draft.7"
        self.git(self.seed, "checkout", "-b", branch)
        (self.seed / "file.txt").write_text("external work\n")
        self.git(self.seed, "commit", "-am", "external work")
        head = self.git(self.seed, "rev-parse", "HEAD")
        self.git(self.seed, "push", str(self.remote), branch)
        name = "tapdata/tapdata"
        pr = {"number": 76, "url": "https://github.com/tapdata/tapdata/pull/76", "repository": name,
              "head_repository": name, "base_ref": "develop", "head_ref": branch, "head_sha": head,
              "state": "OPEN", "draft": True, "source_ref": "fixture:github/pr/76"}
        args = (self.ws, task["issue_key"], task["run_id"], task["_revision"], "op-scope-draft", name,
                branch, "develop", ["file.txt"], "unit tests")
        with self.assertRaisesRegex(ValueError, "远端分支 Head"):
            station.scope_change(*args, "a" * 40, pull_request=dict(pr, head_sha="a" * 40))
        station.scope_change(*args, head, pull_request=pr)
        current = task_store.read_task(self.ws)
        self.assertEqual(current["run_id"], task["run_id"])
        self.assertEqual(current["engineering_baseline"], frozen)
        self.assertEqual(current["repositories"][0]["pull_request"], "76")
        snapshot = station_source.prepare_readiness(self.ws, current)["snapshot"]
        self.assertEqual(snapshot["repositories"][name]["remote_work_sha"], head)
        (self.seed / "file.txt").write_text("new external candidate\n")
        self.git(self.seed, "commit", "-am", "changed candidate")
        self.git(self.seed, "push", str(self.remote), branch)
        with self.assertRaisesRegex(ValueError, "远端工作分支与接管合同不一致"):
            station_source.readiness_snapshot(self.ws, current)
        self.git(self.seed, "push", str(self.remote), "--delete", branch)
        with self.assertRaisesRegex(ValueError, "远端工作分支与接管合同不一致"):
            station_source.readiness_snapshot(self.ws, current)
        current["stage"] = "ci_validation"
        task_store.write_task(self.ws, current)
        receipt = station.scope_change(*args, head, pull_request=pr)
        self.assertEqual(receipt["status"], "done")

    def test_external_continuation_across_epochs_needs_no_old_runtime(self):
        self.prepare_engineering()
        old = self.git(self.seed, 'rev-parse', 'HEAD')
        self.git(self.seed, 'checkout', '-b', 'fix/recovered')
        (self.seed / 'file.txt').write_text('preserved result\n')
        self.git(self.seed, 'add', '.')
        self.git(self.seed, 'commit', '-m', 'preserved result')
        head = self.git(self.seed, 'rev-parse', 'HEAD')
        self.git(self.seed, 'push', str(self.remote), 'fix/recovered')
        # 来源成果已在远端；接管只消费同一标准输入，不访问旧版现场。
        for epoch in (26, 27, 42):
            with self.subTest(epoch=epoch):
                ws = self.root / ('rebuilt-' + str(epoch))
                self.write(self.product / 'contracts/station-state-compatibility.json',
                           {'station_state_epoch': epoch})
                binding = json.loads((self.ws / '.agenticops/station.json').read_text())
                binding['station_id'] = '%032x' % epoch
                self.write(ws / '.agenticops/station.json', binding)
                self.write(ws / '.agenticops/init.json', {'station_state_epoch': epoch, 'cleanup': json.loads((self.product / 'policies/station-clean.json').read_text())})
                task_store.initialize_current(ws)
                for name in ('source', 'config', 'runtime'):
                    (ws / name).mkdir()
                request = dict(self.request, issue_key='TAP-' + str(epoch),
                               continuations={'tapdata/tapdata': {
                                   'work_branch': 'fix/recovered', 'baseline_sha': old,
                                   'expected_head': head}})
                from station_fixture import coordination_proof
                coordination_proof(ws, request['issue_key'])
                from station_fixture import ownership_snapshot
                request['jira_snapshot'] = ownership_snapshot(ws, request['issue_key'])
                station.takeover(ws, request, 'op-recover-' + str(epoch), 0)
                task = task_store.read_task(ws)
                self.assertEqual(old, task['engineering_baseline']['repositories']['tapdata/tapdata']['commit_sha'])
                station.scope_change(ws, task['issue_key'], task['run_id'], task['_revision'],
                                     'op-scope-recovered-' + str(epoch), 'tapdata/tapdata', 'fix/recovered',
                                     'develop', ['file.txt'], 'unit tests', head)
                self.assertEqual(head, self.git(ws / 'source/tapdata/tapdata', 'rev-parse', 'HEAD'))
                self.assertEqual('preserved result\n', (ws / 'source/tapdata/tapdata/file.txt').read_text())
                self.assertFalse((ws / '.agenticops/authorization.json').exists())
                self.assertFalse(list((ws / '.agenticops/evidence').glob('quality-*.json')))


    def test_operation_read_rejects_damaged_done_log(self):
        self.write(self.ws / ".agenticops/operation.json", {"schema_version": 1, "status": "done", "steps": {}})
        with self.assertRaisesRegex(ValueError, "身份"):
            station_operation.read(self.ws)

    def test_operation_read_rejects_digest_mismatch_and_unfinished_done(self):
        request = {"issue_key": "TAP-123"}
        operation = station_operation.begin(self.ws, "takeover", "op-read-check", 0, request)
        operation["request"] = {"changed": True}
        station_operation.save(self.ws, operation)
        with self.assertRaisesRegex(ValueError, "摘要"):
            station_operation.read(self.ws)
        operation["request"] = request
        operation["status"] = "done"
        operation["steps"] = {"sample": {"before": {}, "expected": {}, "receipt": None}}
        station_operation.save(self.ws, operation)
        with self.assertRaisesRegex(ValueError, "未核验"):
            station_operation.read(self.ws)


    def other_repository_state(self):
        path = self.ws / "source/tapdata/tapdata-common-lib"
        return (self.git(path, "rev-parse", "HEAD"), self.git(path, "status", "--porcelain"),
                (path / "file.txt").read_bytes())


    def amend_fixture(self):
        task = self.takeover()
        task["stage"] = "task_intake"
        task_store.write_task(self.ws, task)
        station.scope_change(self.ws, task["issue_key"], task["run_id"], task["_revision"],
                             "op-amend-register", "tapdata/tapdata", None, "develop", ["old"], "unit")
        return task_store.read_task(self.ws)

    def amend_args(self, task, suffix="one"):
        binding = task["task_repositories"]["tapdata/tapdata"]
        return [self.ws, task["issue_key"], task["run_id"], task["_revision"],
                "op-amend-" + suffix, "tapdata/tapdata", baseline.digest(binding),
                self.git(self.ws / "source/tapdata/tapdata", "rev-parse", "HEAD"),
                ["new-" + suffix], "unit and integration", "user:confirmed-minimal-amend"]

    def test_amend_scope_preserves_binding_revokes_and_is_idempotent(self):
        task = self.amend_fixture()
        args = self.amend_args(task)
        before = task["task_repositories"]["tapdata/tapdata"]
        self.write(self.ws / ".agenticops/authorization.json", {"status": "active"})
        station.amend_scope(*args)
        after = task_store.read_task(self.ws)
        expected = dict(before, approved_scope=args[8], verification_method=args[9])
        self.assertEqual(expected, after["task_repositories"]["tapdata/tapdata"])
        self.assertEqual(task["_revision"] + 1, after["_revision"])
        auth = json.loads((self.ws / ".agenticops/authorization.json").read_text())
        self.assertEqual("revoked", auth["status"])
        station.amend_scope(*args)
        self.assertEqual(after, task_store.read_task(self.ws))
        with self.assertRaisesRegex(ValueError, "相同 operation_id"):
            station.amend_scope(*args[:-1], "different-decision")

    def test_amend_scope_rejects_changed_inputs_without_writes(self):
        task = self.amend_fixture()
        args = self.amend_args(task)
        for index, value in ((2, "TAP-123-00000000"), (3, args[3] - 1),
                             (5, "tapdata/not-registered"), (6, "0" * 64),
                             (7, "0" * 40), (8, []), (9, ""), (10, "")):
            with self.subTest(index=index):
                snapshot = {p: p.read_bytes() for p in (self.ws / ".agenticops").rglob("*") if p.is_file()}
                changed = list(args); changed[index] = value
                with self.assertRaises(ValueError):
                    station.amend_scope(*changed)
                self.assertEqual(snapshot, {p: p.read_bytes() for p in snapshot})
        no_op = list(args); no_op[8:10] = [["old"], "unit"]
        with self.assertRaisesRegex(ValueError, "未变化"):
            station.amend_scope(*no_op)
        path = self.ws / "source/tapdata/tapdata"
        for kind in ("untracked", "unstaged", "staged"):
            target = path / ("extra.txt" if kind == "untracked" else "file.txt")
            target.write_text("modified")
            if kind == "staged":
                self.git(path, "add", "file.txt")
            with self.assertRaises(ValueError):
                station.amend_scope(*args)
            if kind == "untracked":
                target.unlink()
            else:
                target.write_text("baseline\n")
                self.git(path, "add", "file.txt")
        self.git(path, "checkout", "--detach")
        with self.assertRaisesRegex(ValueError, "分支或 Head"):
            station.amend_scope(*args)

    def test_amend_scope_rejects_late_stage_or_delivery(self):
        task = self.amend_fixture()
        for stage, changes in (("implementation", {}), ("task_intake", {"deliveries": [{"pr": 1}]}),
                               ("design_review", {"observation": {"results": {"ci": "passed"}}}),
                               ("task_intake", {"disposition": "no_change"})):
            with self.subTest(stage=stage, changes=changes):
                task = task_store.read_task(self.ws)
                task["stage"] = stage
                binding = task["task_repositories"]["tapdata/tapdata"]
                binding.update(deliveries=[], observation=None, disposition="pending")
                binding.update(changes)
                task.pop("repositories", None)
                task_store.write_task(self.ws, task)
                args = self.amend_args(task)
                with self.assertRaises(ValueError):
                    station.amend_scope(*args)

    def test_amend_scope_recovers_each_durable_boundary_once(self):
        task = self.amend_fixture()
        points = [(station_operation, "begin"), (station_operation, "intent"),
                  (authorization, "revoke_authorization"), (task_store, "write_task"),
                  (station_operation, "receipt"), (station_operation, "finish")]
        for index, (module, name) in enumerate(points):
            with self.subTest(point=name):
                task = task_store.read_task(self.ws)
                args = self.amend_args(task, "crash-" + str(index))
                original = getattr(module, name)
                def crash(*a, **kw):
                    original(*a, **kw)
                    raise RuntimeError("injected-crash")
                with mock.patch.object(module, name, side_effect=crash):
                    with self.assertRaisesRegex(RuntimeError, "injected-crash"):
                        station.amend_scope(*args)
                user_file = self.ws / "source/tapdata/tapdata/user-change.txt"
                if name == "write_task":
                    user_file.write_text("preserve user's later edit")
                station.amend_scope(*args)
                result = task_store.read_task(self.ws)
                self.assertEqual(task["_revision"] + 1, result["_revision"])
                self.assertEqual(1, sum(h.get("operation_id") == args[4] for h in result["history"]))
                self.assertEqual("done", station_operation.read(self.ws)["status"])
                if name == "write_task":
                    self.assertEqual("preserve user's later edit", user_file.read_text())
                    user_file.unlink()

    def test_completion_preflight_aggregates_missing_merges_without_writes(self):
        import contextlib
        import copy
        import io
        from types import SimpleNamespace
        from workflow import task as task_cli
        self.prepare_engineering(2)
        task = self.takeover()
        task["stage"] = "ci_validation"
        names = list(task["engineering_baseline"]["repositories"])
        for name in names:
            path = self.ws / "source" / name
            self.git(path, "checkout", "-b", "fix/test")
            self.git(path, "config", "user.email", "test@example.com")
            self.git(path, "config", "user.name", "Test")
            (path / "file.txt").write_text("candidate")
            self.git(path, "add", ".")
            self.git(path, "commit", "-m", "candidate")
            task["task_repositories"][name] = baseline.task_repository(
                task["engineering_baseline"], name, "fix/test", "develop", ["file.txt"], "test")
        task_store.write_task(self.ws, task)
        task = task_store.read_task(self.ws)
        before = copy.deepcopy(task)
        import os
        for name in names:
            path = self.ws / "source" / name / "file.txt"
            os.utime(path, (1, 1))  # 内容未变，普通 git status 会刷新索引 stat 缓存。
        files = {str(p): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        args = SimpleNamespace(dir=str(self.ws), issue_key=task["issue_key"],
                               expected_run_id=task["run_id"], expected_stage="ci_validation", note="test")
        with mock.patch.object(task_checks, "check_advance", return_value=[]):
            result = station.evaluate_completion(self.ws, task)
            self.assertFalse(result["ready"])
            self.assertEqual(2, sum("awaiting_merge" in p for p in result["problems"]))
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                task_cli.cmd_next(args)
            report = json.loads(output.getvalue())
            self.assertFalse(report["advance_ready"])
            self.assertEqual(result["problems"], report["blockers"])
            self.assertEqual("verify_merge", report["delivery_handoff"]["action"])
            self.assertIn("任务仍在进行", report["progress"]["summary"][0])
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(3, task_cli.cmd_advance(args))
        self.assertEqual(before, task)
        self.assertEqual(files, {str(p): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()})

    def test_next_does_not_advertise_advance_during_unfinished_operation(self):
        import contextlib
        import io
        from types import SimpleNamespace
        from workflow import task as task_cli
        task = self.rule_task()
        task["stage"] = "ci_validation"
        task_store.write_task(self.ws, task)
        station_operation.begin(self.ws, "scope_change", "op-scope-pending",
                                task_store.read_current(self.ws)["revision"], {}, task["run_id"])
        output = io.StringIO()
        with mock.patch.object(task_checks, "check_advance", return_value=[]), contextlib.redirect_stdout(output):
            task_cli.cmd_next(SimpleNamespace(dir=str(self.ws), issue_key=task["issue_key"]))
        result = json.loads(output.getvalue())
        self.assertFalse(result["advance_ready"])
        self.assertTrue(any("未完成" in message for message in result["blockers"]))

    def test_completion_rechecks_source_after_successful_preflight(self):
        task = self.takeover()
        task["stage"] = "ci_validation"
        with mock.patch.object(task_checks, "check_advance", return_value=[]):
            self.assertTrue(station.evaluate_completion(self.ws, task)["ready"])
            (self.ws / "source/tapdata/tapdata/file.txt").write_text("later edit")
            with self.assertRaisesRegex(ValueError, "洁净"):
                station.completion_proof(self.ws, task)

    def replan_fixture(self, addition=False):
        from workflow import station_replan
        task = self.takeover()
        station.scope_change(self.ws, task["issue_key"], task["run_id"], task["_revision"],
                             "op-replan-scope", "tapdata/tapdata", None, "develop", ["file.txt"], "fixture")
        task = task_store.read_task(self.ws)
        task["stage"] = "pr_review"
        task["task_repositories"]["tapdata/tapdata"]["observation"] = {"results": {"pull_request": "fixture:pr"}}
        task.pop("repositories", None)
        task_store.write_task(self.ws, task)
        path = self.ws / "source/tapdata/tapdata/file.txt"
        path.write_text("preserve dirty source")
        task = task_store.read_task(self.ws)
        task_store._write_json_atomic(task_store.authorization_path(self.ws, task["issue_key"]), {"status": "active"})
        request = {"reason": "纠正实施方向", "facts": {"fix_plan": "new plan"},
                   "repositories": {"tapdata/tapdata": {"scope": ["file.txt", "new.txt"], "verification": "new test"}},
                   "additions": {}, "impact": {"repositories": ["tapdata/tapdata"], "items": [], "rationale": "源码分析确认影响目标模块"}}
        if addition:
            request["additions"]["tapdata/t-layer3-test"] = {"scope": ["file.txt"], "verification": "test",
                "ref_name": "develop", "commit_sha": self.git(self.seed, "rev-parse", "HEAD")}
            request["impact"]["repositories"].append("tapdata/t-layer3-test")
        prepared = station_replan.prepare(self.ws, task["issue_key"], task["run_id"], request)
        return task, prepared

    def test_replan_preserves_dirty_source_pr_run_and_appends_optional_baseline(self):
        from workflow import station_replan, station_source
        task, prepared = self.replan_fixture(addition=True)
        original = task["engineering_baseline"]
        args = (self.ws, task["issue_key"], task["run_id"], task["_revision"], "op-replan-apply", prepared, "fixture:decision")
        station_replan.apply(*args)
        result = task_store.read_task(self.ws)
        self.assertEqual(task["run_id"], result["run_id"])
        self.assertEqual("design_review", result["stage"])
        self.assertEqual("preserve dirty source", (self.ws / "source/tapdata/tapdata/file.txt").read_text())
        self.assertEqual(original["repositories"]["tapdata/tapdata"], result["engineering_baseline"]["repositories"]["tapdata/tapdata"])
        self.assertEqual("fixture:pr", result["task_repositories"]["tapdata/tapdata"]["observation"]["results"]["pull_request"])
        self.assertEqual(task_store.generated_work_branch(self.ws, task), result["task_repositories"]["tapdata/t-layer3-test"]["work_branch"])
        self.assertEqual(2, result["engineering_baseline"]["revision"])
        self.assertEqual("revoked", json.loads(task_store.authorization_path(self.ws, task["issue_key"]).read_text())["status"])
        with task_store.task_state_lock(self.ws):
            station_source.prepare_readiness(self.ws, result)
            self.assertTrue(station_source.require_readiness(self.ws, result))
        station_replan.apply(*args)
        self.assertEqual(result["_revision"], task_store.read_task(self.ws)["_revision"])
        (self.ws / "source/tapdata/tapdata/file.txt").write_text("later drift")
        with self.assertRaisesRegex(ValueError, "指纹变化"):
            station_source.readiness_snapshot(self.ws, result)

    def test_replan_prepare_rejects_unknown_scope_and_is_readonly(self):
        import copy
        from workflow import station_replan
        task, prepared = self.replan_fixture()
        before = {str(p): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()}
        self.assertEqual(prepared, station_replan.prepare(self.ws, task["issue_key"], task["run_id"], prepared["request"]))
        for kind in ("unknown_repo", "identity", "unknown_item", "missing_impact"):
            request = copy.deepcopy(prepared["request"])
            if kind == "unknown_repo":
                request["additions"]["tapdata/not-allowed"] = {}
            elif kind == "identity":
                request["facts"]["station_contract"] = 0
            elif kind == "unknown_item":
                request["impact"]["items"] = ["not-an-item"]
            else:
                request["impact"]["repositories"] = []
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                station_replan.prepare(self.ws, task["issue_key"], task["run_id"], request)
        self.assertEqual(before, {str(p): p.read_bytes() for p in self.ws.rglob("*") if p.is_file()})

    def withdrawal_fixture(self, additional_optional=None, *, include_pr=True):
        from workflow import ci, station_replan
        self.prepare_engineering()
        optional = "tapdata/t-layer3-test"
        remote = self.root / "optional.git"
        self.git(self.root, "clone", "--bare", str(self.seed), str(remote))
        catalog_path = self.product / "projects/tapdata/repositories.json"
        catalog = json.loads(catalog_path.read_text())
        catalog["repositories"][optional]["origin"] = str(remote)
        self.write(catalog_path, catalog)
        if additional_optional:
            profile_path = self.product / "projects/tapdata/engineering-profiles.json"
            profiles = json.loads(profile_path.read_text())
            profiles["profiles"]["full-application"]["optional_repositories"].append(additional_optional)
            self.write(profile_path, profiles)
        task, prepared = self.replan_fixture(addition=True)
        issue, run = task["issue_key"], task["run_id"]
        station_replan.apply(self.ws, issue, run, task["_revision"], "op-withdraw-add", prepared, "fixture:add")
        task = task_store.read_task(self.ws)
        branch = task["task_repositories"][optional]["work_branch"]
        path = self.ws / "source" / optional
        self.git(self.seed, "commit", "--allow-empty", "-m", "test candidate")
        head = self.git(self.seed, "rev-parse", "HEAD")
        self.git(self.seed, "push", str(remote), "HEAD:refs/heads/" + branch)
        if include_pr:
            self.git(self.seed, "push", str(remote), "HEAD:refs/pull/523/head")
        self.assertNotEqual(self.git(path, "rev-parse", "HEAD"), head)
        (self.ws / "source/tapdata/tapdata/file.txt").write_text("baseline\n")
        task["stage"] = "ci_validation"
        if include_pr:
            next(row for row in task["repositories"] if row["repository"] == optional)["pull_request"] = "523"
        task_store.write_task(self.ws, task)
        task = task_store.read_task(self.ws)
        ci_path = None
        if include_pr:
            ci_path = ci.state_path(self.ws, issue, "523", optional)
            self.write(ci_path, dict(ci.identity(self.ws, issue, optional, "523"), revision=1, history=[]))
        readback = {"repository": optional, "head_repository": optional, "head_branch": branch, "complete": True,
                    "source_ref": "fixture:github", "observed_at": "2026-11-01T03:00:00+00:00",
                    "pull_requests": ([{"number": 523, "head": head, "target_branch": "develop", "state": "OPEN", "merged": False}]
                                      if include_pr else [])}
        request = {"reason": "原测试 PR 独立交接", "facts": {}, "repositories": {}, "additions": {},
                   "withdrawals": {optional: {"owner": "tester", "handoff_ref": "fixture:handoff", "readback": readback}},
                   "impact": {"repositories": [optional], "items": [], "rationale": "本任务仅交付主仓"}}
        return task, optional, request, ci_path

    def test_withdrawal_with_open_pr_preserves_history_and_continues_same_run(self):
        from workflow import ci, pr_ready, quality, station_replan, station_source, task_handoff
        task, optional, request, ci_path = self.withdrawal_fixture()
        issue, run = task["issue_key"], task["run_id"]
        archived_ci = ci_path.read_bytes()
        observed_other_pr = ci.load_state(self.ws, issue, 524, optional)
        ci.save_state(self.ws, issue, 524, observed_other_pr, optional)
        other_ci_path = ci.state_path(self.ws, issue, 524, optional)
        archived_other_ci = other_ci_path.read_bytes()
        prepared = station_replan.prepare(self.ws, issue, run, request)
        args = (self.ws, issue, run, task["_revision"], "op-withdraw-apply", prepared, "fixture:withdraw")
        pending = station_replan.apply(*args)
        self.assertEqual("awaiting_withdrawal_readback", pending["phase"])
        readback = dict(request["withdrawals"][optional]["readback"], observed_at=datetime.now(timezone.utc).isoformat())
        original_receipt = station_operation.receipt
        original_write = task_store.write_task
        transition = {}

        def note_execution_before_switch(base, updated):
            transition.setdefault("old_scope_executed_at", datetime.now(timezone.utc).isoformat())
            return original_write(base, updated)

        def crash_after_write(base, operation, step, value):
            if step == "current":
                raise OSError("crash after withdrawal")
            return original_receipt(base, operation, step, value)

        with (mock.patch.object(task_store, "write_task", side_effect=note_execution_before_switch),
              mock.patch.object(station_operation, "receipt", side_effect=crash_after_write), self.assertRaises(OSError)):
            station_replan.apply(*args, {optional: readback})
        pending_current = task_store.read_task(self.ws)
        self.assertTrue(pending_current["history"][-1].get("evidence_boundary_pending"))
        with self.assertRaisesRegex(ValueError, "新方案已写入"):
            station_replan.abort(self.ws, issue, run, args[4], "fixture:abort")

        def crash_after_boundary(base, operation, step, value):
            if step == "evidence_boundary":
                raise OSError("crash after boundary")
            return original_receipt(base, operation, step, value)

        with mock.patch.object(station_operation, "receipt", side_effect=crash_after_boundary), self.assertRaises(OSError):
            station_replan.apply(*args)
        stored = task_store.read_task(self.ws)
        with self.assertRaisesRegex(ValueError, "新方案已写入"):
            station_replan.abort(self.ws, issue, run, args[4], "fixture:abort")
        station_replan.apply(*args)
        current = task_store.read_task(self.ws)
        self.assertEqual(stored, current)
        boundary = task_store.replan_evidence_boundary(current["history"][-1])
        old = transition["old_scope_executed_at"]
        self.assertGreater(datetime.fromisoformat(boundary), datetime.fromisoformat(old))
        ctx = {"execution_scope_boundaries": {"case-a": boundary}}
        self.assertFalse(quality.execution_in_scope({"executed_at": old, "observed_at": old}, "case-a", ctx))
        self.assertEqual(run, current["run_id"])
        self.assertEqual(task["engineering_baseline"], current["engineering_baseline"])
        self.assertNotIn(optional, current["task_repositories"])
        self.assertIn("已记录撤回仓", station_replan.rollback_problem(self.ws, self.product))
        history = task_store.withdrawn_repositories(current)[optional]
        self.assertEqual(task["task_repositories"][optional], history["binding"])
        self.assertEqual("fixture:handoff", history["handoff_ref"])
        self.assertEqual([], ci.current_states(self.ws, current))
        self.assertEqual(archived_ci, ci_path.read_bytes())
        self.assertEqual(archived_other_ci, other_ci_path.read_bytes())
        packet_path = task_store.interaction_path(self.ws, issue, run, "pr-ready-input.json")
        self.write(packet_path, {"schema_version": 1, "issue_key": issue, "run_id": run,
                                 "pull_requests": [{"repository": optional, "number": 523}]})
        self.assertEqual([], pr_ready.submission_input(self.ws, current)["pull_requests"])
        self.assertNotIn(optional, station_source.readiness_snapshot(self.ws, current)["bindings"])
        with self.assertRaisesRegex(ValueError, "不能在同一 run 重新登记"):
            station.scope_change(self.ws, issue, run, current["_revision"], "op-withdraw-readd", optional,
                                 None, "develop", ["file.txt"], "fixture:test")
        handoff = task_handoff.prepare(self.ws, current, {key: "fixture" for key in ("plan", "progress", "remaining", "environment")})["packet"]
        self.assertEqual("withdrawn", handoff["repositories"][optional]["disposition"])
        fixed = task["engineering_baseline"]["repositories"][optional]["commit_sha"]
        continuations = task_handoff.continuation_input(handoff)
        self.assertEqual({"baseline_sha": fixed}, continuations[optional])
        current["stage"] = "ci_validation"
        with mock.patch.object(task_checks, "check_advance", return_value=[]):
            result = station.evaluate_completion(self.ws, current)
        self.assertTrue(result["ready"], result["problems"])
        self.assertEqual("withdrawn", result["proof"]["dispositions"][optional])
        self.git(self.seed, "push", str(self.root / "optional.git"), "develop")
        old_station = self.ws
        self.ws = self.root / "new-station"
        for name in ("source", "config", "runtime", ".agenticops"):
            (self.ws / name).mkdir(parents=True)
        for filename in ("station.json", "init.json"):
            shutil.copy2(old_station / ".agenticops" / filename, self.ws / ".agenticops" / filename)
        task_store.initialize_current(self.ws)
        from station_fixture import coordination_proof, ownership_snapshot
        coordination_proof(self.ws, issue)
        takeover = dict(self.request, optional_repositories=[optional], continuations=continuations,
                        jira_snapshot=ownership_snapshot(self.ws, issue))
        station.takeover(self.ws, takeover, "op-withdrawn-continuation", 0)
        restored = task_store.read_task(self.ws)
        self.assertEqual(fixed, self.git(self.ws / "source" / optional, "rev-parse", "HEAD"))
        self.assertNotIn(optional, restored["task_repositories"])
        self.assertEqual("restored", task_handoff.restore(self.ws, handoff, baseline.digest(handoff),
            restored["run_id"], restored["_revision"], "fixture:jira", "确认接续", [])["status"])
        self.assertIn("已记录撤回仓", station_replan.rollback_problem(self.ws, self.product))
        second_handoff = task_handoff.prepare(self.ws, task_store.read_task(self.ws),
            {key: handoff[key] for key in ("plan", "progress", "remaining", "environment")})["packet"]
        self.assertEqual(handoff["repositories"][optional], second_handoff["repositories"][optional])
        self.assertEqual(continuations[optional], task_handoff.continuation_input(second_handoff)[optional])

    def test_replan_withdraws_required_connector_without_changing_its_checkout(self):
        from workflow import pr_ready, quality, station_replan, station_source, task_handoff, verification

        self.prepare_engineering(count=3)
        main, connector = "tapdata/tapdata", "tapdata/tapdata-connectors"
        remote = self.root / "connectors.git"
        self.git(self.root, "clone", "--bare", str(self.seed), str(remote))
        catalog_path = self.product / "projects/tapdata/repositories.json"
        catalog = json.loads(catalog_path.read_text())
        catalog["repositories"][connector]["origin"] = str(remote)
        self.write(catalog_path, catalog)
        task = self.takeover()
        issue, run = task["issue_key"], task["run_id"]
        for index, name in enumerate((main, connector)):
            station.scope_change(self.ws, issue, run, task["_revision"], "op-required-withdraw-scope-%s" % index,
                                 name, None, "develop", ["file.txt"], "fixture:test")
            task = task_store.read_task(self.ws)
        task["stage"] = "implementation"
        task_store.write_task(self.ws, task)
        task = task_store.read_task(self.ws)
        binding = task["task_repositories"][connector]
        branch = binding["work_branch"]
        path = station_source.repository_path(self.ws, connector)
        (path / "file.txt").write_text("connector candidate\n")
        self.git(path, "commit", "-am", "candidate")
        head = self.git(path, "rev-parse", "HEAD")
        self.git(path, "push", str(remote), "HEAD:refs/pull/1054/head")
        readback = {"repository": connector, "head_repository": connector, "head_branch": branch,
                    "complete": True, "source_ref": "fixture:closed-pr", "observed_at": "2026-11-01T03:00:00+00:00",
                    "pull_requests": [{"number": 1054, "head": head, "target_branch": "develop",
                                       "state": "CLOSED", "merged": False}]}
        request = {"reason": "撤回无关连接器", "facts": {}, "repositories": {}, "additions": {},
                   "withdrawals": {connector: {"readback": readback, "owner": "tester",
                                               "handoff_ref": "fixture:handoff"}},
                   "impact": {"repositories": [connector], "items": [], "rationale": "主仓验证不使用该候选"}}
        initial = self.git(path, "show-ref")
        original_readback = readback["pull_requests"]
        readback["pull_requests"] = []
        with self.assertRaisesRegex(ValueError, "未核实保全"):
            station_replan.prepare(self.ws, issue, run, request)
        readback["pull_requests"] = original_readback
        (path / "file.txt").write_text("unsaved changes\n")
        with self.assertRaisesRegex(ValueError, "需要洁净"):
            station_replan.prepare(self.ws, issue, run, request)
        self.git(path, "restore", "file.txt")
        prepared = station_replan.prepare(self.ws, issue, run, request)
        args = (self.ws, issue, run, task["_revision"], "op-withdraw-required", prepared, "fixture:scope")
        self.assertIsNone(station_replan.rollback_problem(self.ws, self.product, retained_only=True))
        self.assertEqual("awaiting_withdrawal_readback", station_replan.apply(*args)["phase"])
        self.assertIn(connector, station_replan.rollback_problem(self.ws, self.product, retained_only=True))
        latest = dict(readback, observed_at=datetime.now(timezone.utc).isoformat())
        station_replan.apply(*args, {connector: latest})

        current = task_store.read_task(self.ws)
        self.assertEqual(run, current["run_id"])
        self.assertEqual(task["engineering_baseline"], current["engineering_baseline"])
        self.assertEqual({main}, set(current["task_repositories"]))
        self.assertIn(connector, station_replan.rollback_problem(self.ws, self.product, retained_only=True))
        with task_store.task_state_lock(self.ws):
            readiness = station_source.prepare_readiness(self.ws, current)
        self.assertEqual({main}, set(readiness["fetches"]))
        ctx = quality.context(self.ws, current)
        self.assertEqual([main + " 缺少 source_sync 验证材料"], verification.problems({}, ctx, ["source_sync"]))
        submission = task_store.interaction_path(self.ws, issue, run, "pr-ready-input.json")
        self.write(submission, {"schema_version": 1, "issue_key": issue, "run_id": run,
                                "pull_requests": [{"repository": connector, "number": 1054}]})
        self.assertEqual([], pr_ready.submission_input(self.ws, current)["pull_requests"])
        current["stage"] = "ci_validation"
        with mock.patch.object(task_checks, "check_advance", return_value=[]):
            completion = station.evaluate_completion(self.ws, current)
        self.assertTrue(completion["ready"], completion["problems"])
        self.assertEqual("withdrawn", completion["proof"]["dispositions"][connector])
        packet = task_handoff.prepare(self.ws, current,
            {key: "fixture" for key in ("plan", "progress", "remaining", "environment")})["packet"]
        row = packet["repositories"][connector]
        self.assertEqual("withdrawn", row["disposition"])
        self.assertEqual({"baseline_sha": row["baseline_sha"]}, task_handoff.continuation_input(packet)[connector])
        self.assertEqual(initial, self.git(path, "show-ref"))
        self.assertEqual(branch, self.git(path, "branch", "--show-current"))
        self.assertEqual(head, self.git(path, "rev-parse", "HEAD"))
        self.assertEqual("connector candidate\n", (path / "file.txt").read_text())
        self.git(path, "commit", "--allow-empty", "-m", "unverified drift")
        with self.assertRaisesRegex(ValueError, "已撤回仓检出偏离"):
            station_source.readiness_snapshot(self.ws, current)
        with mock.patch.object(task_checks, "check_advance", return_value=[]):
            self.assertFalse(station.evaluate_completion(self.ws, current)["ready"])

    def test_withdrawal_archive_preserves_independent_target_without_pr(self):
        from workflow import station_replan, task_handoff

        task, optional, request, _ = self.withdrawal_fixture(include_pr=False)
        issue, run = task["issue_key"], task["run_id"]
        task.pop("repositories")
        task["task_repositories"][optional]["target_branch"] = "main"
        task_store.write_task(self.ws, task)
        task = task_store.read_task(self.ws)
        prepared = station_replan.prepare(self.ws, issue, run, request)
        args = (self.ws, issue, run, task["_revision"], "op-withdraw-target", prepared, "fixture:withdraw")
        station_replan.apply(*args)
        readback = dict(request["withdrawals"][optional]["readback"], observed_at=datetime.now(timezone.utc).isoformat())
        station_replan.apply(*args, {optional: readback})
        current = task_store.read_task(self.ws)
        packet = task_handoff.prepare(self.ws, current,
            {key: "fixture" for key in ("plan", "progress", "remaining", "environment")})["packet"]
        row = packet["repositories"][optional]
        self.assertEqual([], row["pull_requests"])
        self.assertEqual("main", row["target_branch"])
        self.assertNotEqual(row["baseline_sha"], row["remote_head"])

    def test_rollback_accepts_ordinary_fixed_baseline_continuation(self):
        from workflow import station_replan

        self.prepare_engineering(count=2)
        repository = "tapdata/tapdata-common-lib"
        self.request["continuations"] = {repository: {"baseline_sha": self.git(self.seed, "rev-parse", "HEAD")}}
        task = self.takeover()
        self.assertEqual(self.request["continuations"], task["engineering_baseline"]["resolution_input"]["continuations"])
        self.assertIsNone(station_replan.rollback_problem(self.ws, self.product))

    def test_ordinary_replan_keeps_legacy_intent_and_rollback_detects_new_intent(self):
        from workflow import station_replan

        task, prepared = self.replan_fixture()
        args = (self.ws, task["issue_key"], task["run_id"], task["_revision"],
                "op-replan-rollback", prepared, "fixture:confirmed")
        with mock.patch.object(task_store, "write_task", side_effect=OSError("interrupt before current")):
            with self.assertRaises(OSError):
                station_replan.apply(*args)
        operation = station_operation.read(self.ws)
        event = operation["steps"]["current"]["expected"]["history"][-1]
        self.assertNotIn("ts", event)
        self.assertIsNone(station_replan.rollback_problem(self.ws, self.product))
        event["ts"] = datetime.now(timezone.utc).isoformat()
        station_operation.save(self.ws, operation)
        self.assertIn("返工操作", station_replan.rollback_problem(self.ws, self.product) or "")
        self.assertEqual("done", station_replan.apply(*args)["status"])
        self.assertIsNone(station_replan.rollback_problem(self.ws, self.product))

    def test_withdrawal_recovery_requires_new_readback_until_current_is_written(self):
        from workflow import station_replan
        task, optional, request, _ = self.withdrawal_fixture()
        issue, run = task["issue_key"], task["run_id"]
        prepared = station_replan.prepare(self.ws, issue, run, request)
        args = (self.ws, issue, run, task["_revision"], "op-withdraw-retry", prepared, "fixture:withdraw")
        original = request["withdrawals"][optional]["readback"]
        station_replan.apply(*args)
        first = dict(original, observed_at=datetime.now(timezone.utc).isoformat())
        interrupted = {}

        def crash_before_current(*_):
            interrupted.update(original, observed_at=datetime.now(timezone.utc).isoformat())
            raise OSError("crash before writing current")

        with mock.patch.object(task_store, "write_task", side_effect=crash_before_current), self.assertRaises(OSError):
            station_replan.apply(*args, {optional: first})
        self.assertIn(optional, task_store.read_task(self.ws)["task_repositories"])
        pending = station_replan.apply(*args, {optional: interrupted})
        self.assertEqual("awaiting_withdrawal_readback", pending["phase"])
        with self.assertRaisesRegex(ValueError, "本次工位准备完成后"):
            station_replan.apply(*args, {optional: interrupted})
        latest = dict(first, observed_at=datetime.now(timezone.utc).isoformat(), source_ref="fixture:retry")
        station_replan.apply(*args, {optional: latest})
        current = task_store.read_task(self.ws)
        self.assertEqual(latest, current["history"][-1]["withdrawal_readbacks"][optional])
        self.assertEqual("done", station_replan.apply(*args)["status"])

    def test_withdrawal_requires_pr_readback_after_local_preparation(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from workflow import quality, station_replan, station_source, task as task_cli
        addition = "tapdata/tapdata-web"
        task, optional, request, _ = self.withdrawal_fixture(additional_optional=addition)
        issue, run = task["issue_key"], task["run_id"]
        rules_path = self.product / "projects/tapdata/quality.json"
        rules = json.loads(rules_path.read_text())
        rules["task_classes"].append(task["task_class"])
        self.write(rules_path, rules)
        main = "tapdata/tapdata"
        item = "optional-case"
        head = self.git(self.ws / "source" / optional, "rev-parse", "HEAD")
        plan = {"id": item, "checkpoint": "q4-acceptance", "timing": "after_fix", "case_ref": "TAP-T2",
                "case_version": "v1", "case_status": "existing", "method": "integration", "repository": optional,
                "target_revision": head, "criterion": "验证辅助仓", "expected_result": "PASS", "scope": "fixture"}
        quality.apply(self.ws, issue, run, 0, {"action": "item", "payload": {"plan": plan, "reason": "登记配套检查"}})
        cross_request = {"reason": "配套场景原需跨仓运行", "facts": {"fix_plan": "两仓协作验收"},
                         "repositories": {}, "additions": {},
                         "impact": {"repositories": [main, optional], "items": [item], "rationale": "验证两仓",
                                    "cross_repository_checks": {item: [main, optional]}}}
        cross_prepared = station_replan.prepare(self.ws, issue, run, cross_request)
        station_replan.apply(self.ws, issue, run, task["_revision"], "op-withdraw-deps", cross_prepared, "fixture:deps")
        task = task_store.read_task(self.ws)
        self.assertEqual({item: [main, optional]}, task["replan"]["item_dependencies"])
        head = self.git(self.seed, "rev-parse", "develop")
        self.git(self.seed, "push", str(self.remote), "develop")
        request["additions"][addition] = {"scope": ["file.txt"], "verification": "fixture",
                                          "ref_name": "develop", "commit_sha": head}
        request["impact"]["repositories"].append(addition)
        request["impact"]["items"].append(item)
        with self.assertRaisesRegex(ValueError, "联合验收须明确替代检查"):
            station_replan.prepare(self.ws, issue, run, request)
        replacement = dict(plan, id="main-replacement", repository=main, case_ref="fixture:main")
        quality.apply(self.ws, issue, run, 1, {"action": "item", "payload": {
            "plan": replacement, "reason": "保留主仓的验收覆盖"}})
        request["impact"]["items"].append(replacement["id"])
        request["impact"]["replacement_checks"] = {item: [replacement["id"]]}
        with self.assertRaisesRegex(ValueError, "联合验收涉及的保留仓未列入影响范围"):
            station_replan.prepare(self.ws, issue, run, request)
        request["impact"]["repositories"].append(main)
        original_quality = quality.load(self.ws, task)
        prepared = station_replan.prepare(self.ws, issue, run, request)
        self.assertEqual({"TAP-T2": [optional, main]}, prepared["jira_test_coverage"])
        args = (self.ws, issue, run, task["_revision"], "op-withdraw-final", prepared, "fixture:withdraw")
        original = request["withdrawals"][optional]["readback"]
        before_apply = dict(original, observed_at=datetime.now(timezone.utc).isoformat())
        # 数据下载或补修期间 PR 关闭，所有已知 Git refs 仍不变。
        pending = station_replan.apply(*args, {optional: before_apply})
        self.assertEqual("running", pending["status"])
        self.assertEqual("awaiting_withdrawal_readback", pending["phase"])
        prepared_path = self.root / "prepare.json"
        self.write(prepared_path, prepared)
        stdout = StringIO()
        with redirect_stdout(stdout):
            code = task_cli.cmd_replan(SimpleNamespace(replan_action="apply", dir=self.ws, issue_key=issue,
                expected_run_id=run, expected_revision=task["_revision"], operation_id=args[4], input=prepared_path,
                decision_ref=args[6], withdrawal_readback=None))
        self.assertEqual(2, code)
        self.assertEqual(pending["withdrawal_readback_after"], json.loads(stdout.getvalue())["withdrawal_readback_after"])
        self.assertEqual(head, self.git(self.ws / "source" / addition, "rev-parse", "HEAD"))
        self.assertNotIn(addition, task_store.read_task(self.ws)["task_repositories"])
        self.assertIn(optional, task_store.read_task(self.ws)["task_repositories"])
        with self.assertRaisesRegex(ValueError, "本次工位准备完成后"):
            station_replan.apply(*args, {optional: before_apply})
        closed = dict(original, observed_at=datetime.now(timezone.utc).isoformat(),
                      pull_requests=[dict(original["pull_requests"][0], state="CLOSED")])
        with mock.patch.object(station_source, "prepare_repositories") as prepare_sources:
            with self.assertRaisesRegex(ValueError, "事实已变化"):
                station_replan.apply(*args, {optional: closed})
            prepare_sources.assert_not_called()
        self.assertIn(optional, task_store.read_task(self.ws)["task_repositories"])
        # 同一已确认状态重新出现时，只需重新回读，源码准备仍沿原操作保留。
        station_replan.apply(*args)
        reopened = dict(original, observed_at=datetime.now(timezone.utc).isoformat())
        self.assertEqual("done", station_replan.apply(*args, {optional: reopened})["status"])
        current = task_store.read_task(self.ws)
        self.assertNotIn(optional, current["task_repositories"])
        self.assertIn(addition, current["task_repositories"])
        self.assertNotIn("item_dependencies", current["replan"])
        self.assertEqual({item: [main, optional]}, current["history"][-2]["request"]["impact"]["cross_repository_checks"])
        self.assertEqual(prepared["jira_test_coverage"], current["history"][-1]["jira_test_coverage"])
        self.assertEqual(original_quality, quality.load(self.ws, current))

    def test_withdrawal_rejects_changed_pr_and_missing_handoff(self):
        from workflow import station_replan
        task, optional, request, _ = self.withdrawal_fixture()
        issue, run = task["issue_key"], task["run_id"]
        row = request["withdrawals"][optional]
        handoff = row.pop("handoff_ref")
        with self.assertRaisesRegex(ValueError, "独立交接来源"):
            station_replan.prepare(self.ws, issue, run, request)
        row["handoff_ref"] = handoff
        prepared = station_replan.prepare(self.ws, issue, run, request)
        stale = dict(row["readback"], observed_at="2026-11-01T03:01:00+00:00")
        self.assertLess(datetime.fromisoformat(stale["observed_at"]), datetime.fromisoformat(prepared["prepared_at"]))
        with self.assertRaisesRegex(ValueError, "本次 prepare 完成后"):
            station_replan.apply(self.ws, issue, run, task["_revision"], "op-withdraw-stale", prepared,
                                 "fixture:withdraw", {optional: stale})
        readback = dict(row["readback"], observed_at=datetime.now(timezone.utc).isoformat())
        for merged, error in ((True, "已合并"), (False, "事实已变化")):
            with self.subTest(merged=merged), self.assertRaisesRegex(ValueError, error):
                latest = dict(readback, pull_requests=[dict(readback["pull_requests"][0], state="CLOSED", merged=merged)])
                station_replan.apply(self.ws, issue, run, task["_revision"], "op-withdraw-drift", prepared,
                                     "fixture:withdraw", {optional: latest})
        self.assertEqual(task, task_store.read_task(self.ws))

    def test_withdrawal_allows_closed_pr_at_baseline_without_handoff(self):
        from workflow import station_replan

        task, optional, request, _ = self.withdrawal_fixture()
        issue, run = task["issue_key"], task["run_id"]
        frozen = task["engineering_baseline"]["repositories"][optional]["commit_sha"]
        branch = task["task_repositories"][optional]["work_branch"]
        remote = self.root / "optional.git"
        self.git(remote, "update-ref", "refs/pull/523/head", frozen)
        self.git(remote, "update-ref", "refs/heads/" + branch, frozen)
        readback = request["withdrawals"][optional]["readback"]
        readback["pull_requests"][0].update(head=frozen, state="CLOSED", target_branch="maintenance/deleted")
        request["withdrawals"][optional] = {"readback": readback}
        prepared = station_replan.prepare(self.ws, issue, run, request)
        args = (self.ws, issue, run, task["_revision"], "op-withdraw-closed", prepared, "fixture:withdraw")
        station_replan.apply(*args)
        fresh = dict(readback, observed_at=datetime.now(timezone.utc).isoformat())
        self.assertEqual("done", station_replan.apply(*args, {optional: fresh})["status"])
        self.assertNotIn(optional, task_store.read_task(self.ws)["task_repositories"])

    def test_withdrawal_requires_target_of_closed_pr_with_candidate(self):
        from workflow import station_replan

        task, optional, request, _ = self.withdrawal_fixture()
        issue, run = task["issue_key"], task["run_id"]
        readback = request["withdrawals"][optional]["readback"]
        branch = "maintenance/deleted"
        readback["pull_requests"][0].update(state="CLOSED", target_branch=branch)
        expected = "撤回仓远端目标分支无法核实.*" + branch
        with self.assertRaisesRegex(ValueError, expected):
            station_replan.prepare(self.ws, issue, run, request)
        remote = self.root / "optional.git"
        frozen = task["engineering_baseline"]["repositories"][optional]["commit_sha"]
        self.git(remote, "update-ref", "refs/heads/" + branch, frozen)
        prepared = station_replan.prepare(self.ws, issue, run, request)
        args = (self.ws, issue, run, task["_revision"], "op-withdraw-missing-base", prepared, "fixture:withdraw")
        station_replan.apply(*args)
        self.git(remote, "update-ref", "-d", "refs/heads/" + branch)
        latest = dict(readback, observed_at=datetime.now(timezone.utc).isoformat())
        with self.assertRaisesRegex(ValueError, expected):
            station_replan.apply(*args, {optional: latest})
        self.assertIn(optional, task_store.read_task(self.ws)["task_repositories"])

    def test_withdrawal_detects_drift_of_pr_target_other_than_task_target(self):
        from workflow import station_replan

        task, optional, request, _ = self.withdrawal_fixture()
        issue, run = task["issue_key"], task["run_id"]
        readback = request["withdrawals"][optional]["readback"]
        candidate = readback["pull_requests"][0]["head"]
        readback["pull_requests"][0]["target_branch"] = "main"
        prepared = station_replan.prepare(self.ws, issue, run, request)
        args = (self.ws, issue, run, task["_revision"], "op-withdraw-other-base", prepared, "fixture:withdraw")
        station_replan.apply(*args)
        fresh = dict(readback, observed_at=datetime.now(timezone.utc).isoformat())
        # 模拟 PR 合到 main 并保留工作分支，登记的 develop 与 PR Head 均未变化。
        self.git(self.root / "optional.git", "update-ref", "refs/heads/main", candidate)
        with self.assertRaisesRegex(ValueError, "候选已进入.*目标分支"):
            station_replan.apply(*args, {optional: fresh})
        self.assertIn(optional, task_store.read_task(self.ws)["task_repositories"])

    def test_withdrawal_rejects_candidate_in_target_history_without_pr(self):
        from workflow import station_replan

        task, optional, request, _ = self.withdrawal_fixture(include_pr=False)
        issue, run = task["issue_key"], task["run_id"]
        remote = self.root / "optional.git"
        target_ref = "refs/heads/" + task["task_repositories"][optional]["target_branch"]
        prior_target = self.git(remote, "rev-parse", target_ref)
        self.git(self.seed, "push", str(remote), "HEAD:" + target_ref)
        with self.assertRaisesRegex(ValueError, "候选已进入.*目标分支"):
            station_replan.prepare(self.ws, issue, run, request)
        self.git(remote, "update-ref", target_ref, prior_target)
        prepared = station_replan.prepare(self.ws, issue, run, request)
        args = (self.ws, issue, run, task["_revision"], "op-withdraw-delivered", prepared, "fixture:withdraw")
        station_replan.apply(*args)
        candidate = self.git(self.seed, "rev-parse", "HEAD")
        self.git(self.seed, "commit", "--allow-empty", "-m", "remote target moves beyond candidate")
        target = self.git(self.seed, "rev-parse", "HEAD")
        self.assertNotEqual(candidate, target)
        self.git(self.seed, "push", str(remote), "HEAD:" + target_ref)
        fresh = dict(request["withdrawals"][optional]["readback"], observed_at=datetime.now(timezone.utc).isoformat())
        with self.assertRaisesRegex(ValueError, "候选已进入.*目标分支"):
            station_replan.apply(*args, {optional: fresh})
        self.assertIn(optional, task_store.read_task(self.ws)["task_repositories"])

    def test_replan_after_withdrawal_refreshes_unwritten_scope_boundary(self):
        from workflow import station_replan

        task, optional, request, _ = self.withdrawal_fixture()
        issue, run = task["issue_key"], task["run_id"]
        prepared = station_replan.prepare(self.ws, issue, run, request)
        args = (self.ws, issue, run, task["_revision"], "op-withdraw-scope", prepared, "fixture:withdraw")
        station_replan.apply(*args)
        readback = dict(request["withdrawals"][optional]["readback"], observed_at=datetime.now(timezone.utc).isoformat())
        station_replan.apply(*args, {optional: readback})
        task = task_store.read_task(self.ws)
        request = {"reason": "调整保留仓的范围", "facts": {"fix_plan": "修订保留仓"},
                   "repositories": {}, "additions": {},
                   "impact": {"repositories": ["tapdata/tapdata"], "items": [], "rationale": "继续当前仓"}}
        prepared = station_replan.prepare(self.ws, issue, run, request)
        args = (self.ws, issue, run, task["_revision"], "op-replan-after-withdrawal", prepared, "fixture:replan")
        with mock.patch.object(task_store, "write_task", side_effect=OSError("interrupt before current")):
            with self.assertRaises(OSError):
                station_replan.apply(*args)
        self.assertEqual(task, task_store.read_task(self.ws))
        observed_during_interruption = datetime.now(timezone.utc)
        station_replan.apply(*args)
        updated = task_store.read_task(self.ws)
        boundary = datetime.fromisoformat(updated["history"][-1]["ts"])
        self.assertGreater(boundary, observed_during_interruption)
        station_replan.apply(*args)
        self.assertEqual(updated, task_store.read_task(self.ws))

    def test_replan_rejects_drift_before_revoking_authorization(self):
        from workflow import station_replan
        task, prepared = self.replan_fixture()
        (self.ws / "source/tapdata/tapdata/file.txt").write_text("new user edit")
        with self.assertRaisesRegex(ValueError, "事实已变化"):
            station_replan.apply(self.ws, task["issue_key"], task["run_id"], task["_revision"], "op-replan-drift", prepared, "fixture:decision")
        self.assertEqual("active", json.loads(task_store.authorization_path(self.ws, task["issue_key"]).read_text())["status"])
        self.assertEqual("pr_review", task_store.read_task(self.ws)["stage"])

    def test_replan_recovers_after_current_write_without_duplicate_history(self):
        from workflow import station_replan
        task, prepared = self.replan_fixture()
        args = (self.ws, task["issue_key"], task["run_id"], task["_revision"], "op-replan-current", prepared, "fixture:decision")
        original = station_operation.receipt
        def receipt(base, operation, name, result):
            if name == "current":
                raise OSError("crash after current")
            return original(base, operation, name, result)
        with mock.patch.object(station_operation, "receipt", side_effect=receipt), self.assertRaises(OSError):
            station_replan.apply(*args)
        station_replan.apply(*args)
        current = task_store.read_task(self.ws)
        self.assertEqual(1, sum(h.get("event") == "replan" for h in current["history"]))
        self.assertEqual("done", station_operation.read(self.ws)["status"])

    def test_replan_recovers_created_branch_without_checkout_of_old_source(self):
        from workflow import station_replan
        task, prepared = self.replan_fixture(addition=True)
        args = (self.ws, task["issue_key"], task["run_id"], task["_revision"], "op-replan-branch", prepared, "fixture:decision")
        original = station_operation.receipt
        def receipt(base, operation, name, result):
            if name.startswith("replan-branch:"):
                raise OSError("crash after branch")
            return original(base, operation, name, result)
        with mock.patch.object(station_operation, "receipt", side_effect=receipt), self.assertRaises(OSError):
            station_replan.apply(*args)
        station_replan.apply(*args)
        self.assertEqual("preserve dirty source", (self.ws / "source/tapdata/tapdata/file.txt").read_text())
        self.assertEqual("done", station_operation.read(self.ws)["status"])


    def test_replan_resumes_revoke_clone_and_before_current_crashes(self):
        from workflow import station_replan, station_source
        for phase in ('revoke', 'clone', 'before-current'):
            with self.subTest(phase=phase):
                case = StationTests()
                case.setUp()
                try:
                    task, prepared = case.replan_fixture(addition=True)
                    args = (case.ws, task['issue_key'], task['run_id'], task['_revision'], 'op-replan-' + phase, prepared, 'fixture:confirmed')
                    if phase == 'revoke':
                        original = station_operation.receipt
                        def crash(base, op, name, observed):
                            if name == 'revoke':
                                raise OSError('crash after revoke')
                            return original(base, op, name, observed)
                        patch = mock.patch.object(station_operation, 'receipt', side_effect=crash)
                    elif phase == 'clone':
                        original = station_source.prepare_repositories
                        def crash(*a, **kw):
                            original(*a, **kw)
                            raise OSError('crash after clone')
                        patch = mock.patch.object(station_source, 'prepare_repositories', side_effect=crash)
                    else:
                        original = task_store.write_task
                        def crash(base, value):
                            if value.get('replan'):
                                raise OSError('crash before current')
                            return original(base, value)
                        patch = mock.patch.object(task_store, 'write_task', side_effect=crash)
                    with patch, self.assertRaises(OSError):
                        station_replan.apply(*args)
                    self.assertEqual('revoked', json.loads(task_store.authorization_path(case.ws, task['issue_key']).read_text())['status'])
                    station_replan.apply(*args)
                    current = task_store.read_task(case.ws)
                    self.assertEqual(task['run_id'], current['run_id'])
                    self.assertEqual('preserve dirty source', (case.ws / 'source/tapdata/tapdata/file.txt').read_text())
                    self.assertEqual(1, sum(row.get('event') == 'replan' for row in current['history']))
                    self.assertEqual('done', station_operation.read(case.ws)['status'])
                finally:
                    case.doCleanups()

    def test_multi_repository_follow_up(self):
        import contextlib
        import io
        from types import SimpleNamespace
        from workflow import repository_delivery, station_replan, task as task_cli

        for mode in ("reuse", "new_branch"):
            with self.subTest(mode=mode):
                fixture = self if mode == "reuse" else StationTests()
                if fixture is not self:
                    fixture.setUp()
                    self.addCleanup(fixture.doCleanups)
                fixture.prepare_engineering(2)
                names = list(fixture.request["explicit_branches"])
                self.assertEqual(2, len(names))
                first, second = names
                seed_b, remote_b = fixture.root / "seed-b", fixture.root / "remote-b.git"
                fixture.git(fixture.root, "clone", "--branch", "develop", str(fixture.remote), str(seed_b))
                fixture.git(seed_b, "config", "user.email", "test@example.com")
                fixture.git(seed_b, "config", "user.name", "Test")
                fixture.git(fixture.root, "clone", "--bare", str(seed_b), str(remote_b))
                catalog = fixture.product / "projects/tapdata/repositories.json"
                config = json.loads(catalog.read_text())
                config["repositories"][second]["origin"] = str(remote_b)
                fixture.write(catalog, config)
                task = fixture.takeover()
                run = task["run_id"]
                issue = task["issue_key"]
                for index, name in enumerate(names):
                    station.scope_change(fixture.ws, issue, run, task["_revision"], "op-multirepo-%s" % index,
                                         name, None, "develop", ["file.txt"], "test")
                    task = task_store.read_task(fixture.ws)
                # 交付回归从已获准开发的阶段开始，外部 PR 回读来自隔离 Git 的实际合并。
                task["stage"] = "ci_validation"
                task_store.write_task(fixture.ws, task)

                def candidate(name, content):
                    path = fixture.ws / "source" / name
                    fixture.git(path, "config", "user.email", "test@example.com")
                    fixture.git(path, "config", "user.name", "Test")
                    (path / "file.txt").write_text(content)
                    fixture.git(path, "add", "file.txt")
                    fixture.git(path, "commit", "-m", content)
                    return fixture.git(path, "rev-parse", "HEAD")

                def record(name, pr, row=None, repair=None):
                    path = fixture.root / "delivery.json"
                    if row:
                        fixture.write(path, row)
                    args = SimpleNamespace(dir=str(fixture.ws), issue_key=issue, expected_run_id=run,
                                           repo=name, pr=str(pr), ci=None, delivery_input=str(path) if row else None,
                                           repair_delivery_digest=repair,
                                           decision_ref="fixture:confirmed-repair" if repair else None)
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(0, task_cli.cmd_repository_record(args))

                def merge(name, pr, head, target_checkout, target_remote):
                    work = fixture.ws / "source" / name
                    fixture.git(target_checkout, "fetch", str(work), head)
                    fixture.git(target_checkout, "merge", "--no-ff", "--no-edit", "FETCH_HEAD")
                    merged = fixture.git(target_checkout, "rev-parse", "HEAD")
                    fixture.git(target_checkout, "push", str(target_remote), "develop")
                    return {"repository": name, "pr": str(pr), "target_branch": "develop",
                            "candidate_head": head, "pr_head": head,
                            "merged_at": "2026-09-15T01:%02d:00Z" % pr,
                            "merge_commit": merged, "readback_ref": "fixture:local-merge-%s" % merged}

                first_head = candidate(first, "A1")
                first_merge = merge(first, 1, first_head, fixture.seed, fixture.remote)
                record(first, 1, first_merge)
                stage = task_store.read_task(fixture.ws)
                before = stage["engineering_baseline"]["digest"]
                request = {"reason": "B 联调发现 A1 缺少组合行为", "facts": {}, "repositories": {}, "additions": {},
                           "follow_up": {first: mode}, "impact": {"repositories": names, "items": [],
                                                                   "rationale": "A 补修并回归 B 调用"}}
                prepared = station_replan.prepare(fixture.ws, issue, run, request)
                args = (fixture.ws, issue, run, stage["_revision"], "op-multirepo-replan", prepared, "fixture:decision")
                if mode == "new_branch":
                    receipt = station_operation.receipt
                    def interrupt(base, operation, step, result):
                        if step.startswith("follow-up-branch:"):
                            raise OSError("interrupted")
                        return receipt(base, operation, step, result)
                    with mock.patch.object(station_operation, "receipt", side_effect=interrupt):
                        with self.assertRaisesRegex(OSError, "interrupted"):
                            station_replan.apply(*args)
                    abandoned = prepared["follow_ups"][first]["branch"]
                    station_replan.abort(fixture.ws, issue, run, args[4], "fixture:abort")
                    original_branch = stage["task_repositories"][first]["work_branch"]
                    path = fixture.ws / "source" / first
                    self.assertEqual(original_branch, fixture.git(path, "branch", "--show-current"))
                    self.assertEqual(first_head, fixture.git(path, "rev-parse", "refs/heads/" + abandoned))
                    prepared = station_replan.prepare(fixture.ws, issue, run, request)
                    self.assertNotEqual(abandoned, prepared["follow_ups"][first]["branch"])
                    args = (fixture.ws, issue, run, prepared["revision"], "op-multirepo-retry", prepared, "fixture:retry")
                    with mock.patch.object(station_operation, "receipt", side_effect=interrupt):
                        with self.assertRaisesRegex(OSError, "interrupted"):
                            station_replan.apply(*args)
                station_replan.apply(*args)
                resumed = task_store.read_task(fixture.ws)
                first_binding = resumed["task_repositories"][first]
                self.assertEqual(run, resumed["run_id"])
                self.assertEqual(before, resumed["engineering_baseline"]["digest"])
                self.assertEqual([first_merge], first_binding["deliveries"])
                self.assertIsNone(repository_delivery.current(first_binding, first_head))
                self.assertEqual(mode == "reuse",
                                 first_binding["work_branch"] == stage["task_repositories"][first]["work_branch"])
                self.assertEqual(first_binding["work_branch"], fixture.git(fixture.ws / "source" / first, "branch", "--show-current"))

                second_head = candidate(second, "B invokes A2")
                record(second, 3, merge(second, 3, second_head, seed_b, remote_b))
                next_head = candidate(first, "A2")
                record(first, 2)
                candidate_task = task_store.read_task(fixture.ws)
                candidate_task["stage"] = "ci_validation"
                task_store.write_task(fixture.ws, candidate_task)
                # 授权和项目质量另有完整契约回归。这里不 mock Git、交付选择或完成判定。
                with mock.patch.object(task_checks, "check_advance", return_value=[]):
                    self.assertFalse(station.evaluate_completion(fixture.ws, candidate_task)["ready"])
                    follow_up = merge(first, 2, next_head, fixture.seed, fixture.remote)
                    with self.assertRaisesRegex(ValueError, "目标"):
                        record(first, 2, dict(follow_up, target_branch="main"))
                    record(first, 2, follow_up)
                    revision = task_store.read_task(fixture.ws)["_revision"]
                    record(first, 2, follow_up)
                    current = task_store.read_task(fixture.ws)
                    self.assertEqual(revision, current["_revision"])
                    self.assertEqual("A2", (fixture.ws / "source" / first / "file.txt").read_text())
                    self.assertEqual("B invokes A2", (fixture.ws / "source" / second / "file.txt").read_text())
                    result = station.evaluate_completion(fixture.ws, current)
                    self.assertTrue(result["ready"], result["problems"])
                    self.assertEqual({"1", "2", "3"}, {row["pr"] for row in result["proof"]["deliveries"]})
                    advance = SimpleNamespace(dir=str(fixture.ws), issue_key=issue, expected_run_id=run,
                                              expected_stage="ci_validation", note="fixture:实测组合")
                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(0, task_cli.cmd_advance(advance))
                    self.assertEqual("completed", task_store.read_task(fixture.ws)["stage"])

    def test_no_change_disposition_is_frozen_in_completion_proof(self):
        task = self.takeover()
        task["stage"] = "ci_validation"
        task["task_repositories"]["tapdata/tapdata"] = baseline.task_repository(task["engineering_baseline"], "tapdata/tapdata", "fix/check", "develop", ["file.txt"], "test")
        with mock.patch.object(task_checks, "check_advance", return_value=[]):
            proof = station.completion_proof(self.ws, task)
        self.assertNotEqual(task["task_repositories"]["tapdata/tapdata"].get("disposition"), "no_change")
        self.assertEqual(proof["dispositions"]["tapdata/tapdata"], "no_change")


if __name__ == "__main__":
    unittest.main(testRunner=TimedTestRunner)

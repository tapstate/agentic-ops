"""隔离安装、两个分散工位、入口确认和会话交接。使用临时 Git 与替身 Agent。"""
import json
import os
from pathlib import Path
import pty
import shlex
import shutil
import threading
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_task_update


class EntryTests(unittest.TestCase):
    def test_registration_preserves_replaced_registry(self):
        from bootstrap import station_registry
        path = station_registry.registry_path(self.install)
        original = path.read_bytes()
        replacement = self.root / "replacement"
        replacement.write_text("changed during registration")
        read = station_registry.load_registry

        def replace_after_read(root):
            stations = read(root)
            replacement.replace(path)
            return stations

        with mock.patch.object(station_registry, "load_registry", side_effect=replace_after_read):
            with self.assertRaises(ValueError):
                station_registry.register(self.install, self.root / "other")
        self.assertEqual("changed during registration", path.read_text())
        path.unlink()
        replacement.write_bytes(original)
        path.symlink_to(replacement)
        with self.assertRaises(ValueError):
            station_registry.register(self.install, self.root / "other")
        self.assertTrue(path.is_symlink())
        self.assertEqual(original, replacement.read_bytes())

    def test_missing_or_broken_registry_never_becomes_a_single_new_station(self):
        from workflow import station_operation, task_store
        with mock.patch.dict(os.environ, AGENTICOPS_EXECUTION_ID="a" * 32):
            with task_store.task_state_lock(self.station, ownership=False):
                station_operation.begin(self.station, "takeover", "op-unfinished-1", 0,
                                        {"issue_key": "TAP-101", "jira_snapshot": {"issue": {"id": "101"}}})
        self.assertEqual("resume", self.project("status", "--issue", "TAP-101")["status"])
        registry = self.install / ".local/stations.json"
        original = registry.read_bytes()
        operation = self.station / ".agenticops/operation.json"
        receipt = operation.read_bytes()
        wiring = self.station / ".agenticops/init.json"
        inode = wiring.stat().st_ino
        new = self.root / "new"
        registry.unlink()
        for contents in (None, b"[]", b'{"schema_version": true, "stations": []}'):
            if contents is not None:
                registry.write_bytes(contents)
            for args in (("list", "--json"), ("init", "--station", str(new), "--project", "tapdata"),
                         ("repair", "--station", str(self.station))):
                with self.subTest(contents=contents, args=args):
                    result = self.run_cmd(str(self.install / "agenticops"), "station", *args, check=False)
                    self.assertNotEqual(0, result.returncode, result.stdout)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(contents, registry.read_bytes() if registry.exists() else None)
                    self.assertFalse(new.exists())
                    self.assertEqual(inode, wiring.stat().st_ino)
                    self.assertEqual(receipt, operation.read_bytes())
        registry.write_bytes(original)
        self.assertEqual("resume", self.project("status", "--issue", "TAP-101")["status"])

        # 有效清单仅漏登记一条时，核实原工位后仍可从同一安装修复。
        registry.write_text(json.dumps({"schema_version": 1, "stations": []}))
        self.run_cmd(str(self.install / "agenticops"), "station", "repair", "--station", str(self.station))
        self.assertEqual(str(self.station), self.project("status", "--issue", "TAP-101")["station"])
        self.assertEqual(receipt, operation.read_bytes())

    def test_station_and_pool_cannot_enclose_or_enter_selected_project(self):
        self.project("open", "--confirm-path", str(self.entry))
        registry = self.install / ".local/stations.json"
        before = registry.read_bytes()
        new = self.root / "separate"
        for station, pool in ((self.entry.parent, None), (new, self.entry.parent),
                              (new, self.entry), (new, self.entry / "cache")):
            with self.subTest(station=station, pool=pool):
                extra = ("--source-pool", str(pool)) if pool else ()
                result = self.run_cmd(str(self.install / "agenticops"), "station", "init",
                                      "--project", "tapdata", "--station", str(station), *extra, check=False)
                self.assertNotEqual(0, result.returncode, result.stdout)
                self.assertIn("统一项目入口", result.stderr)
                self.assertEqual(before, registry.read_bytes())
                self.assertFalse(new.exists())
                self.assertFalse((station / ".agenticops").exists())
        self.assertTrue(self.project("status")["entry_ready"])
        # 入口异常时不影响绑定完整的旧工位启动。
        (self.install / ".local/project-entries/tapdata.json").write_text("invalid")
        self.assertIn("session-ready", self.start().stdout)

    setUp = test_task_update.TaskUpdateTests.setUp
    run_cmd = test_task_update.TaskUpdateTests.run_cmd
    commit = test_task_update.TaskUpdateTests.commit
    advance = test_task_update.TaskUpdateTests.advance
    start = test_task_update.TaskUpdateTests.start
    approved_start = test_task_update.TaskUpdateTests.approved_start

    @property
    def entry(self):
        return self.root / "project home" / "TapData"

    def project(self, *args, ok=True, **env):
        result = self.run_cmd(str(self.install / "agenticops"), "project", *args,
                              "--project", "tapdata", "--json", check=False,
                              env={**self.env, "AGENTIC_OPS_PROJECT_DIR": str(self.entry), **env})
        if not ok:
            self.assertNotEqual(0, result.returncode, result.stdout)
            self.assertNotIn("Traceback", result.stderr)
            return result.stderr
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def python_environment(self):
        """隐藏验收进程注入的解释器；临时 PATH 只暴露本次用例需要的系统工具。"""
        tools = self.root / 'shell-tools'
        tools.mkdir()
        for name in ('bash', 'sh', 'git', 'env', 'cat', 'pwd', 'mkdir', 'basename', 'dirname',
                     'mktemp', 'readlink', 'mv', 'rm', 'ps', 'uname', 'getconf', 'ldd',
                     'sha256sum', 'shasum', 'chmod', 'rmdir', 'ln', 'cp', 'touch', 'tr', 'sort', 'grep', 'sed', 'head', 'awk', 'cut'):
            if source := shutil.which(name):
                (tools / name).symlink_to(source)
        home = self.root / 'python home'
        home.mkdir()
        return dict(HOME=str(home), PATH=str(tools), GIT_CONFIG_GLOBAL=str(self.root / 'gitconfig'),
                    GIT_CONFIG_NOSYSTEM='1', GIT_ALLOW_PROTOCOL='file', GIT_NO_LAZY_FETCH='1',
                    LANG='en_US.UTF-8', AGENTIC_OPS_PYTHON='', UV_PYTHON_INSTALL_DIR=str(home / 'uv'),
                    PYENV_ROOT=str(home / 'pyenv'))

    def test_install_finds_local_uv_then_ignores_default_python(self):
        env = self.python_environment()
        tools = Path(env['PATH'])
        destination = self.root / "product 'two"
        marker = self.root / 'default-used'
        for name, script in (
            ('uv', 'test "$*" = "python find --no-python-downloads 3.12" || exit 9\n'
                   'printf "%s\\n" ' + shlex.quote(sys.executable)),
            ('python3', 'echo wrong >> ' + shlex.quote(str(marker)) + '; exit 1'),
            ('curl', 'exit 93'),
        ):
            (tools / name).write_text('#!/bin/sh\n' + script + '\n')
            (tools / name).chmod(0o755)
        cmd = ['bash', str(self.seed / 'bootstrap/install.sh'), '--repository', str(self.seed),
               '--install-home', str(destination), '--branch', 'channel']
        invalid = self.run_cmd(*cmd, env=dict(env, AGENTIC_OPS_PYTHON='/missing/python'),
                               check=False)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn('AGENTIC_OPS_PYTHON', invalid.stderr)
        self.assertFalse(destination.exists())
        result = self.run_cmd(*cmd, '--confirm-python-download', env=env)
        self.assertIn('复用', result.stderr)
        self.assertFalse((destination / '.local/python').exists())
        self.assertTrue(marker.exists())
        marker.unlink()
        (tools / 'uv').unlink()
        self.run_cmd(str(destination / 'agenticops'), 'version', env=env)
        self.assertFalse(marker.exists())
        (tools / 'python3').unlink()
        place = self.root / "works 'here"
        self.run_cmd(str(destination / 'agenticops'), 'station', 'init', '--station', str(place),
                     '--project', 'tapdata', '--agent', 'codex', env=env)
        self.run_cmd(str(place / 'agenticops'), 'station', 'doctor', env=env)
        self.run_cmd(str(destination / 'agenticops'), 'update', '--check', env=env)

    def test_download_requires_consent_and_verified_archive(self):
        env = self.python_environment()
        tools = Path(env['PATH'])
        marker = self.root / 'curl-invoked'
        tar = self.root / 'tar-invoked'
        (tools / 'curl').write_text('#!/bin/sh\necho curl >> ' + shlex.quote(str(marker)) +
            '\nwhile [ "$1" != --output ]; do shift; done\nprintf bad > "$2"\n')
        (tools / 'tar').write_text('#!/bin/sh\necho tar > ' + shlex.quote(str(tar)) + '\nexit 3\n')
        for exe in ('curl', 'tar'):
            (tools / exe).chmod(0o755)
        # 在临时检出内直接测试确认边界，测试机即使有系统 3.12 也不会跳过该分支。
        cmd = ['bash', str(self.seed / 'bootstrap/python-download.sh'), 'install', str(self.install)]
        local = self.install / '.local'

        def installation_state():
            files = ('product.json', 'stations.json', 'venv/product/pyvenv.cfg')
            return sorted(p.name for p in local.iterdir()), {name: (local / name).read_bytes() for name in files}

        before = installation_state()

        def assert_preserved():
            self.assertEqual(before, installation_state())
            for directory in (local, self.seed / '.local'):
                self.assertFalse(os.path.lexists(directory / 'python'))
                self.assertFalse(list(directory.glob('.python-install.*')))

        result = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--confirm-python-download', result.stderr)
        self.assertFalse(marker.exists())
        assert_preserved()
        master, slave = pty.openpty()
        try:
            os.write(master, b'n\n')
            denied = subprocess.run(cmd, env=env, stdin=slave, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn('已取消', denied.stderr)
            self.assertFalse(marker.exists())
            assert_preserved()
        finally:
            os.close(slave)
            os.close(master)
        rejected = self.run_cmd(*cmd, '--confirm-python-download', env=env, check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn('SHA-256 校验失败', rejected.stderr)
        self.assertEqual(marker.read_text(), 'curl\n')
        self.assertFalse(tar.exists())
        assert_preserved()

    def test_python_repair_requires_stop_and_preserves_station(self):
        from bootstrap import product_access
        env = self.python_environment()
        (Path(env['PATH']) / 'python3.12').symlink_to(sys.executable)
        paths = [self.install / '.local/product.json', self.install / '.local/stations.json',
                 self.station / '.agenticops/current-task.json', self.station / '.agenticops/station.json',
                 self.station / '.agenticops/init.json']
        before = [p.read_bytes() for p in paths]
        cli = str(self.install / 'agenticops')
        venv = self.install / '.local/venv/product'
        (venv / 'bin/python').unlink()
        (venv / 'retain').write_text('old')
        self.assertIn('repair-python', self.run_cmd(cli, 'version', env=env, check=False).stderr)
        self.assertNotEqual(self.run_cmd(cli, 'repair-python', env=env, check=False).returncode, 0)
        with product_access.lease(self.install):
            blocked = self.run_cmd(cli, 'repair-python', '--writers-stopped', env=env, check=False)
            self.assertNotEqual(blocked.returncode, 0)
        self.assertFalse((venv / 'bin/python').exists())
        self.run_cmd(cli, 'repair-python', '--writers-stopped', env=env)
        self.assertTrue((venv / 'bin/python').exists())
        self.assertEqual(['old'], [p.read_text() for p in (self.install / '.local').glob('python-backup-*/product/retain')])
        (venv / 'pyvenv.cfg').unlink()
        self.assertIn('repair-python', self.run_cmd(cli, 'version', env=env, check=False).stderr)
        self.run_cmd(cli, 'repair-python', '--writers-stopped', env=env)
        self.assertTrue((venv / 'pyvenv.cfg').is_file())
        self.run_cmd(str(self.station / 'agenticops'), 'station', 'doctor', env=env)
        self.assertEqual(before, [p.read_bytes() for p in paths])

    def test_repair_accepts_only_local_download_staging(self):
        # 用真实 3.12 模拟下载并校验完毕的暂存目录，离线覆盖从暂存到正式位置的切换。
        local = self.install / '.local'
        (local / 'venv/product/bin/python').unlink()
        old = local / 'python'
        old.mkdir()
        (old / 'marker').write_text('old')
        for folder in ('unrelated', '.python-repair.abcdefgh'):
            staged = local / folder / 'python/bin/python3.12'
            staged.parent.mkdir(parents=True)
            staged.symlink_to(sys._base_executable)
            result = self.run_cmd(str(staged), '-IB', str(self.install / 'bootstrap/python_runtime.py'),
                                  'repair', '--root', str(self.install), '--writers-stopped',
                                  '--downloaded', check=False)
            if folder == 'unrelated':
                self.assertNotEqual(0, result.returncode)
                self.assertIn('下载暂存位置', result.stderr)
                self.assertTrue((old / 'marker').is_file())
            else:
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertFalse(staged.exists())
                self.assertTrue((old / 'bin/python3.12').is_file())
                self.assertEqual(['old'], [p.read_text() for p in local.glob('python-backup-*/python/marker')])
        self.assertTrue((local / 'venv/product/bin/python').is_file())

    def test_install_commands_as_documented_from_empty_directory(self):
        # 只把文档中的产品仓库重定向到临时本地 Git，两个入口都不得使用真实账号。
        for name in ("AGENTS.md", "CLAUDE.md", ".agentic-ops-source"):
            shutil.copy2(test_task_update.ROOT / name, self.seed / name)
        self.commit("include installation instructions")
        self.run_cmd("git", "-C", str(self.seed), "branch", "main")
        self.run_cmd("git", "-C", str(self.seed), "config", "uploadpack.allowFilter", "true")
        empty = self.root / "start here"
        empty.mkdir()
        scratch = self.root / "transient files"
        scratch.mkdir()
        gh = self.root / "bin/gh"
        gh.write_text('#!/bin/sh\ncat "$AO_TEST_SCRIPT"\nexit "${AO_TEST_STATUS:-0}"\n')
        gh.chmod(0o755)
        for name, page, start in (("ssh", "usage-guide.md", "(d=$(mktemp"),
                                  ("gh", "usage/gh-one-click-install.md", "(s=$(gh")):
            guide = (self.seed / "docs" / page).read_text()
            command, = [s for s in guide.splitlines() if s.startswith(start)]
            home = self.root / ("new developer " + name)
            home.mkdir()
            env = dict(self.env, HOME=str(home), TMPDIR=str(scratch), AGENTIC_OPS_HOME="",
                       AGENTIC_OPS_PYTHON=sys.executable, GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_COUNT="1",
                       GIT_NO_LAZY_FETCH="1",
                       GIT_CONFIG_KEY_0=f"url.{self.seed.as_uri()}.insteadOf",
                       GIT_CONFIG_VALUE_0="git@github.com:tapstate/agentic-ops.git",
                       AO_TEST_SCRIPT=str(self.seed / "bootstrap/install.sh"))

            def execute(**extra):
                return subprocess.run(["bash", "-c", command], cwd=empty, env={**env, **extra},
                                      text=True, capture_output=True, timeout=60)

            product = home / ".agentic-ops"
            failed = execute(AO_TEST_STATUS="1", GIT_CONFIG_COUNT="0")
            self.assertNotEqual(0, failed.returncode)
            self.assertFalse(product.exists())
            result = execute()
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn("project open --project tapdata", result.stdout)
            self.assertIn("安装目录会话", (product / "AGENTS.md").read_text())
            self.assertIn("AGENTS.md", (product / "CLAUDE.md").read_text())
            state = (product / ".local/product.json").read_bytes()
            self.assertEqual("installed", json.loads(state)["mode"])
            self.assertFalse((home / "AgentProjects").exists())
            self.assertFalse((home / "AgentStations").exists())
            again = execute()
            self.assertNotEqual(0, again.returncode)
            self.assertIn("安装目录已存在", again.stderr)
            self.assertEqual(state, (product / ".local/product.json").read_bytes())
            self.assertFalse(list(empty.iterdir()))
            self.assertFalse(list(scratch.iterdir()))

    def test_guided_install_binds_the_already_open_project(self):
        # 从已打开的项目执行原文中的命令，使用单独安装和一个已登记的分散工位。
        guide = (self.install / "docs/usage/agent-guided-install.md").read_text()
        preview, status = [line for line in guide.splitlines() if '/agenticops" project ' in line]
        self.entry.mkdir(parents=True)
        env = dict(self.env, HOME=str(self.root), AGENTIC_OPS_HOME=str(self.install),
                   AGENTIC_OPS_PROJECT_DIR=str(self.root / "default"))
        registry = self.install / ".local/stations.json"
        original = registry.read_bytes()

        def execute(command):
            result = subprocess.run(["bash", "-c", command], env=env, cwd=self.entry,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(0, result.returncode, result.stderr)
            return json.loads(result.stdout)

        first = execute(preview)
        self.assertEqual("confirmation_required", first["status"])
        self.assertEqual(str(self.entry), first["directory"])
        self.assertFalse(list(self.entry.iterdir()))
        self.assertFalse((self.install / ".local/project-entries/tapdata.json").exists())
        self.run_cmd(*shlex.split(first["confirmation_command"]), env=env)
        for result in (execute(status), execute(preview)):
            self.assertTrue(result["entry_ready"])
            self.assertEqual(str(self.entry), result["directory"])
            self.assertEqual(str(self.install), result["product_root"])
            self.assertEqual("tapdata", result["project"])
            self.assertEqual([str(self.station)], [row["station"] for row in result["stations"]])
            self.assertNotIn("confirmation_command", result)
        self.assertEqual(original, registry.read_bytes())
        self.assertFalse((self.root / "default").exists())
        self.assertFalse((self.entry / ".agenticops").exists())
        self.assertFalse((self.entry / "source").exists())
        self.assertIn("project prepare", (self.entry / "AGENTS.md").read_text())

    def test_first_confirmation_then_reuse_even_if_default_changes(self):
        config = self.install / ".local/project-entries/tapdata.json"
        default = self.project("open", HOME=str(self.root), AGENTIC_OPS_PROJECT_DIR="")
        self.assertEqual(str(self.root / "AgentProjects/TapData"), default["directory"])
        preview = self.project("open")
        self.assertEqual("confirmation_required", preview["status"])
        self.assertEqual(str(self.entry), preview["directory"])
        self.assertFalse(config.exists())
        self.assertFalse(self.entry.parent.exists())
        custom = self.root / "custom folder"
        self.project("open", "--path", str(custom), "--confirm-path", str(self.entry), ok=False)
        self.assertFalse(self.entry.exists())
        self.assertFalse(custom.exists())
        data = self.project("open", "--path", str(custom), "--confirm-path", str(custom))
        self.assertTrue(data["entry_ready"])
        self.assertTrue((custom / ".agents/skills/tapdata-task").is_symlink())
        guide = (custom / "AGENTS.md").read_text()
        self.assertIn("project status", guide)
        self.assertIn("project prepare --project tapdata --json", guide)
        self.assertIn("worker.start_command", guide)
        self.assertNotIn("__PROJECT_", guide)
        self.assertIn("atlassian", (custom / ".mcp.json").read_text())
        self.assertFalse((custom / ".agenticops").exists())
        self.assertFalse((custom / "source").exists())
        saved = config.stat().st_mtime_ns
        self.assertEqual(str(custom), self.project("open")["directory"])
        self.assertEqual(saved, config.stat().st_mtime_ns)
        self.assertFalse(self.entry.exists())
        self.assertEqual("available", self.project("status", "--issue", "TAP-555")["status"])
        self.project("status", "--issue", "AO-339", ok=False)
        old = custom / "AGENTS.md"
        old.write_text("my edits")
        self.project("open", ok=False)
        self.assertEqual(old.read_text(), "my edits")

    def test_parallel_previews_require_the_original_directory(self):
        first, other = self.entry, self.root / "other"
        self.project("open", "--path", str(other))
        self.project("open", "--confirm-path", str(first))
        self.project("open", "--path", str(other), "--confirm-path", str(other), ok=False)
        self.assertFalse(other.exists())
        preview = self.project("open", "--path", str(other))
        self.assertIn("--previous-path", preview["confirmation_command"])
        self.project("open", "--path", str(other), "--confirm-path", str(other), "--previous-path", str(first))
        self.assertEqual(str(other), self.project("status")["directory"])
        self.assertTrue((first / "AGENTS.md").exists())

    def test_interrupted_entry_only_repairs_matching_generated_files(self):
        self.project("open", "--confirm-path", str(self.entry))
        (self.entry / "AGENTS.md").unlink()
        self.project("status", ok=False)
        self.assertTrue(self.project("open")["entry_ready"])
        self.assertIn("project status", (self.entry / "AGENTS.md").read_text())

    def test_conflict_aliases_and_no_user_file_overwrite(self):
        victim = self.root / "victim"
        victim.mkdir()
        link = self.root / "link"
        link.symlink_to(victim)
        for path in (self.install / "entry", self.station / "entry", self.root / "pool" / "entry",
                     self.seed / "entry", link / "entry", self.root):
            self.project("open", "--path", str(path), "--confirm-path", str(path), ok=False)
        self.assertEqual([], list(victim.iterdir()))
        self.entry.mkdir(parents=True)
        (self.entry / "mine").write_text("keep")
        self.project("open", "--confirm-path", str(self.entry), ok=False)
        self.assertEqual(["mine"], os.listdir(self.entry))
        self.assertFalse((self.install / ".local/project-entries").exists())

    def test_upgrade_rediscovery_and_in_place_stations(self):
        other = self.root / "second volume" / "other"
        self.run_cmd(str(self.install / "agenticops"), "station", "init", "--station", str(other),
                     "--project", "tapdata", "--agent", "claude")
        before = (self.install / ".local/stations.json").read_bytes()
        current = self.station / ".agenticops/current-task.json"
        snapshot = current.read_bytes()
        self.advance()
        result = self.approved_start()
        self.assertIn("project open --project tapdata", result.stderr)
        self.assertFalse(self.entry.exists())
        data = self.project("open", "--confirm-path", str(self.entry))
        self.assertEqual({str(self.station), str(other)}, {r["station"] for r in data["stations"]})
        self.assertEqual([str(other)], [r["station"] for r in data["stations"] if r["needs_refresh"]])
        self.assertEqual(before, (self.install / ".local/stations.json").read_bytes())
        self.assertEqual(snapshot, current.read_bytes())
        self.assertFalse((self.entry / "station").exists())
        nested = self.run_cmd(str(self.install / "agenticops"), "station", "init", "--project",
                              "tapdata", "--station", str(self.entry / "nested"), check=False)
        self.assertNotEqual(0, nested.returncode)
        self.assertFalse((self.entry / "nested").exists())
        self.assertEqual(before, (self.install / ".local/stations.json").read_bytes())
        # 桌面直开不经过 station start，提示路径前需更新旧接线，并拦住损坏的指引。
        desktop_path = os.pathsep.join([str(Path(sys.executable).parent), "/usr/bin", "/bin"])
        args = ("prepare", "--issue", "TAP-199", "--agent", "claude")
        info = self.project("status", *args[1:], PATH=desktop_path)
        self.assertIn("project prepare", info["handoff"])
        self.assertNotIn("打开 " + str(other), info["handoff"])
        self.assertTrue(any(row["needs_refresh"] for row in info["stations"]))
        ready = self.project(*args, PATH=desktop_path)
        self.assertNotIn("worker", ready)
        self.assertIn(str(other), ready["handoff"])
        self.assertFalse(any(row["needs_refresh"] for row in self.project("status")["stations"]))
        self.assertEqual(snapshot, current.read_bytes())
        (other / "AGENTS.md").write_text("manual edits")
        message = self.project(*args, ok=False, PATH=desktop_path)
        self.assertIn("doctor 未通过", message)
        self.assertEqual("manual edits", (other / "AGENTS.md").read_text())

    def test_override_drift_and_suggested_new_station(self):
        bad_default = {"AGENTIC_OPS_PROJECT_DIR": "invalid"}
        self.project("open", "--path", str(self.entry), "--confirm-path", str(self.entry), **bad_default)
        moved = self.root / "moved"
        self.entry.rename(moved)
        preview = self.project("open")
        self.assertEqual("confirmation_required", preview["status"])
        self.assertFalse(self.entry.exists())
        self.entry.symlink_to(moved, target_is_directory=True)
        self.project("open", ok=False)
        other = self.root / "different"
        self.project("open", "--path", str(other), "--confirm-path", str(other),
                     "--previous-path", str(self.entry))
        self.assertTrue(self.entry.is_symlink())
        blocked = self.project("status", "--agent", "claude", "--issue", "TAP-103", HOME=str(self.root))
        self.assertEqual("unavailable", blocked["status"])
        self.assertEqual(2, len(blocked["station_commands"]))
        self.assertFalse((self.root / "AgentStations").exists())
        self.assertEqual("available", self.project("status", "--agent", "codex", "--issue", "TAP-103")["status"])
        with mock.patch("shutil.which", return_value=None), mock.patch.object(
                sys, "path", [str(Path(__file__).resolve().parents[1] / "bootstrap"), *sys.path]):
            from bootstrap import project_entry
            with mock.patch.object(project_entry.sys, "stdin", mock.Mock(isatty=lambda: True)), \
                 mock.patch.object(project_entry.sys, "stdout", mock.Mock(isatty=lambda: True)), \
                 self.assertRaisesRegex(ValueError, "PATH"):
                project_entry.launch(self.install, "tapdata", "codex", other, {"issue_key": None}, None, None)

    def test_prepare_reuses_then_initializes_only_when_needed(self):
        from bootstrap.station_paths import StationDirectory
        env = {"HOME": str(self.root), "AGENTICOPS_PROJECT_TARGET": "{}"}
        args = ("prepare", "--issue", "TAP-102", "--agent", "codex")
        parent = self.root / "AgentStations"
        self.project(*args, ok=False, **env)
        self.assertFalse(parent.exists())
        self.project("open", "--confirm-path", str(self.entry), **env)
        first = self.project(*args, **env)
        self.assertEqual(str(self.station), first["worker"]["cwd"])
        no_client = self.project(*args, PATH=os.pathsep.join([str(Path(sys.executable).parent),
                                                              "/usr/bin", "/bin"]), **env)
        self.assertNotIn("worker", no_client)
        self.assertFalse(no_client["start_commands"])
        self.assertIn(str(self.station), no_client["handoff"])
        self.assertIn("TAP-102", no_client["handoff"])
        nested = self.project(*args, ok=False, AGENTICOPS_PROJECT_TARGET='{"issue_key":"TAP-101"}')
        self.assertIn("独立工位会话", nested)
        self.assertFalse(parent.exists())
        occupied = parent / "tapdata-1"
        occupied.mkdir(parents=True)
        # 即使已存在的目录为空也不擅用。模拟另一个会话已在第一工位启动。
        with StationDirectory(self.station) as other:
            other.lock_directory()
            self.project("prepare", "--agent", "codex", "--issue", "OTHER-123", ok=False, **env)
            self.assertEqual([occupied], list(parent.iterdir()))
            second = self.project(*args, GIT_CONFIG_GLOBAL=os.devnull, **env)
            selected = parent / "tapdata-2"
            self.assertEqual(str(selected), second["initialized_station"])
            self.assertEqual(str(selected), second["worker"]["cwd"])
            self.assertEqual("git_name", second["configuration"]["missing"])
            self.assertEqual("TAP-102", second["worker"]["issue_key"])
            self.assertEqual([], list(occupied.iterdir()))
            self.assertEqual([], list((selected / "source").iterdir()))
            current = json.loads((selected / ".agenticops/current-task.json").read_text())
            self.assertFalse(current.get("current") or current.get("execution_control"))
            again = self.project(*args, **env)
            self.assertNotIn("initialized_station", again)
            self.assertEqual(2, len(again["stations"]))
            self.run_cmd(*shlex.split(second["configuration"]["command"]))
            self.assertNotIn("configuration", self.project(*args, **env))
            stale = self.run_cmd(*shlex.split(first["worker"]["start_command"]), check=False)
            self.assertNotEqual(0, stale.returncode)
            self.assertIn("重新准备本票", stale.stderr)

    def test_prepare_never_replaces_an_inaccessible_station_or_follows_an_alias(self):
        from bootstrap.station_paths import StationDirectory
        env = {"HOME": str(self.root)}
        args = ("prepare", "--agent", "codex", "--issue", "TAP-102")
        self.project("open", "--confirm-path", str(self.entry))
        moved = self.station.rename(self.root / "offline")
        blocked = self.project(*args, **env)
        self.assertEqual("unverified", blocked["status"])
        self.assertNotIn("worker", blocked)
        self.assertFalse((self.root / "AgentStations").exists())
        moved.rename(self.station)
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "AgentStations").symlink_to(outside, target_is_directory=True)
        with StationDirectory(self.station) as station:
            station.lock_directory()
            self.project(*args, ok=False, **env)
        self.assertEqual([], list(outside.iterdir()))

    def test_terminal_launch_scopes_and_handoff(self):
        self.project("open", "--confirm-path", str(self.entry))
        other = self.root / "zz second"
        self.run_cmd(str(self.install / "agenticops"), "station", "init", "--station", str(other),
                     "--project", "tapdata", "--agent", "codex")
        agent = self.root / "bin/codex"
        result = self.root / "observed.json"
        agent.write_text("""#!/usr/bin/env python3
import json, os, pathlib, subprocess
if os.environ.get("AGENTICOPS_REQUESTED_ISSUE") == "TAP-101":
    status = json.loads(subprocess.check_output([os.environ["TEST_CLI"], "project", "status",
                        "--project", "tapdata", "--issue", "TAP-102", "--agent", "codex", "--json"]))
    assert status["stations"][0]["project_session_open"]
    assert status["station"] == os.environ["TEST_SECOND"]
    # 另一条项目对话在首票尚未领取时再次发起同一票，不得另选空位或初始化。
    duplicate = json.loads(subprocess.check_output([os.environ["TEST_CLI"], "project", "prepare",
                           "--project", "tapdata", "--issue", "TAP-101", "--agent", "codex", "--json"],
                          env={**os.environ, "AGENTICOPS_PROJECT_TARGET": "{}"}))
    assert duplicate["status"] == "session_open" and duplicate["station"] is None
    assert "原会话" in duplicate["handoff"] and "worker" not in duplicate
pathlib.Path(os.environ["TEST_OUTPUT"]).write_text(json.dumps([
    os.getcwd(), os.environ.get("AGENTICOPS_EXECUTION_ID"),
    json.loads(os.environ["AGENTICOPS_PROJECT_TARGET"]),
    os.environ.get("AGENTICOPS_REQUESTED_ISSUE")]))
""")
        master, slave = pty.openpty()
        def drain():
            try:
                while os.read(master, 4096):
                    pass
            except OSError:
                pass  # 关闭最后一个从端后 Linux 返回 EIO。
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        self.addCleanup(os.close, master)
        self.addCleanup(reader.join, 2)
        self.addCleanup(os.close, slave)
        def invoke(*extra):
            args = [str(self.install / "agenticops"), "project", "start",
                    "--project", "tapdata", "--agent", "codex", *extra]
            proc = subprocess.run(args, stdin=slave, stdout=slave, stderr=subprocess.PIPE,
                                  text=True, timeout=60, env={**self.env, "TEST_OUTPUT": str(result),
                                    "TEST_CLI": str(self.install / "agenticops"), "TEST_SECOND": str(other)})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(result.read_text())

        self.assertEqual(invoke(), [str(self.entry), None, {}, None])
        prepared = self.project("prepare", "--agent", "codex", "--issue", "TAP-101")
        worker = prepared["worker"]
        self.assertNotIn("AGENTICOPS_EXECUTION_ID", json.dumps(worker))
        request = shlex.split(worker["start_command"])
        self.assertEqual(["project", "start", "--project", "tapdata"], request[1:5])
        # 宿主在独立工作区使用准备结果，启动命令不能换票或借给其它工位。
        stale = self.run_cmd(*[v if v != "TAP-101" else "TAP-102" for v in request], check=False)
        self.assertIn("重新准备本票", stale.stderr)
        first = invoke("--issue", worker["issue_key"], "--expected-target", request[-1])
        self.assertEqual("available", self.project("status", "--issue", "TAP-101")["status"])
        self.advance()
        offer = json.loads(self.run_cmd(str(self.install / "agenticops"), "update", "--check", "--probe").stdout)
        second = invoke("--issue", "TAP-102", "--update-current-ref", offer["original_ref"],
                        "--update-target-ref", offer["target_ref"])
        self.assertEqual(str(self.station), first[0])
        self.assertEqual(str(self.station), second[0])
        self.assertNotEqual(first[1], second[1])
        self.assertEqual("TAP-101", first[2]["issue_key"])
        self.assertEqual("TAP-102", second[3])
        state = json.loads((self.station / ".agenticops/current-task.json").read_text())
        self.assertIsNone(state["current"])
        self.assertIsNone(state.get("execution_control"))

    def test_cancel_edit_and_confirm(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bootstrap"))
        self.addCleanup(sys.path.pop, 0)
        from bootstrap.project_entry import confirm
        overview = self.project("status")
        with mock.patch("builtins.input", side_effect=["", str(self.entry), "y"]):
            self.assertIsNone(confirm(self.install, "tapdata", self.entry, overview))
            self.assertEqual(self.entry, confirm(self.install, "tapdata", self.root / "default", overview))
        self.assertFalse(self.entry.exists())


if __name__ == "__main__":
    unittest.main()

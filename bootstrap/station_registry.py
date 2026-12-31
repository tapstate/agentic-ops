#!/usr/bin/env python3
"""Product Root 本机工位登记与受控维护命令。"""
from __future__ import annotations

# 产品入口：先取得租约，再重新加载本版脚本；导入库模块不启动 CLI。
if __name__ == "__main__" and not globals().get("_AO_PRODUCT_ENTRY"):
    from pathlib import Path as _AoPath
    _ao_loader = _AoPath(__file__).resolve().parents[1] / "bootstrap/product_access.py"
    _ao_namespace = {"__file__": str(_ao_loader), "_AO_LOADER_SOURCE": _ao_loader.read_bytes()}
    exec(compile(_ao_namespace["_AO_LOADER_SOURCE"], str(_ao_loader), "exec"), _ao_namespace)
    raise SystemExit(_ao_namespace["python_entry"](__file__))


import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import subprocess
import sys
import stat
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from workflow import execution, station_layout, station_operation, task_store  # noqa: E402
from workflow import project_rules, station_context  # noqa: E402
from bootstrap import shared_repositories  # noqa: E402
from bootstrap.product_version import describe  # noqa: E402
from bootstrap.station_compatibility import load_station_registry, require_station_can_adopt
from bootstrap.station_paths import StationDirectory, station_artifact_path  # noqa: E402


SCHEMA_VERSION = 1
STATE_DIRECTORY = ".agenticops"
REGISTRY_NAME = "stations.json"
STATION_GATE_EVENTS = Path("events.jsonl")


def registry_path(product_root):
    return product_root / ".local" / REGISTRY_NAME


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_json(path, label):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("%s无法读取：%s" % (label, error)) from error


def load_registry(product_root):
    # 只有首次安装或 setup 可以新建空登记。补登时不得用单条路径覆盖丢失的完整清单。
    return load_station_registry(product_root, required=True)


def initialize_registry(product_root):
    path = registry_path(product_root)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    relative = path.relative_to(product_root)
    with registry_lock(product_root), StationDirectory(product_root) as tree:
        if tree.exists(relative):
            load_registry(product_root)
        else:
            tree.write_json_atomic(relative, {"schema_version": SCHEMA_VERSION, "stations": []})


@contextmanager
def registry_lock(product_root):
    """登记会原子替换。短时锁住稳定父目录，防止工位分派核对与保存意图之间变更登记。"""
    directory = registry_path(product_root).parent
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not os.path.samestat(os.fstat(fd), directory.lstat()):
            raise ValueError("工位登记目录身份变化，请核实原安装")
        yield
    finally:
        os.close(fd)


def _set_registration(product_root, station, registered):
    station = str(Path(station).resolve())
    relative = registry_path(product_root).relative_to(product_root)
    with registry_lock(product_root), StationDirectory(product_root) as tree:
        tree.lstat(relative)  # 写前由同一目录句柄复核读取前观察到的文件身份。
        stations = set(load_registry(product_root))
        if (station in stations) == registered:
            return
        if registered:
            stations.add(station)
        else:
            stations.remove(station)
        tree.write_json_atomic(relative, {"schema_version": SCHEMA_VERSION, "stations": sorted(stations)})


def register(product_root, station):
    _set_registration(product_root, station, True)


def unregister(product_root, station):
    _set_registration(product_root, station, False)


def require_lifecycle_owner(product_root):
    """仅允许公共入口在持有 Product Root 生命周期锁时修改登记。"""
    owner_path = Path(product_root).resolve() / ".local" / "lifecycle.lock" / "owner"
    try:
        owner = int(owner_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError) as error:
        raise ValueError("工位登记变更需要 Product Root 生命周期锁") from error
    if owner != os.getppid():
        raise ValueError("工位登记生命周期锁不属于当前公共入口")


def binding_status(product_root, station, tree=None):
    station = Path(station)
    if not station.exists():
        return "missing", "路径不存在"
    if not station.is_dir():
        return "invalid", "路径不是目录"
    if tree is None:
        try:
            with StationDirectory(station) as opened:
                return binding_status(product_root, station, opened)
        except ValueError as error:
            return "invalid", str(error)
    relative = Path(STATE_DIRECTORY) / "station.json"
    if not tree.is_file(relative):
        return "invalid", "缺少 .agenticops/station.json"
    try:
        document = tree.read_json(relative, "工位绑定")
    except ValueError:
        return "unreadable", "工位绑定不可读取"
    try:
        station_context.validate_binding(document)
    except ValueError as error:
        return "invalid", str(error)
    if document.get("product_root") != str(product_root.resolve()):
        return "rebound", "已绑定到其它 Product Root"
    return "tracked", "绑定正常"


def require_tracked(product_root, station, tree=None):
    status, reason = binding_status(product_root, station, tree)
    if status != "tracked":
        raise ValueError("工位不可由当前 Product Root 操作：%s（%s）" % (station, reason))


def select_targets(args, product_root):
    if args.station:
        return [Path(args.station).resolve()]
    if args.all:
        return [Path(item) for item in load_registry(product_root)]
    raise ValueError("需要指定 --station <目录> 或显式指定 --all")


def show_targets(action, targets, details=None):
    print("将执行工位操作：%s" % action)
    if not targets:
        print("- 没有匹配的已登记工位")
        return
    for path in targets:
        suffix = (details or {}).get(str(path))
        print("- %s%s" % (path, "：%s" % suffix if suffix else ""))


def confirm(args):
    if args.yes:
        print("已通过 --yes 确认执行。")
        return
    if not sys.stdin.isatty():
        raise ValueError("非交互环境拒绝执行；请先核对上方列表，再在交互终端确认或显式传入 --yes")
    answer = input("确认执行？[y/N] ").strip().lower()
    if answer not in ("y", "yes"):
        raise ValueError("用户取消工位操作")


def refresh(product_root, station):
    subprocess.run([sys.executable, str(product_root / "bootstrap" / "render.py"), "--install-home", str(product_root), "--station", str(station), "--refresh", "--quiet"], check=True)
    register(product_root, station)


def wiki_repository(product_root, station):
    require_tracked(product_root, station)
    profile = project_rules.load_profile(station=station)
    repository = profile.get("wiki_repository")
    if not isinstance(repository, str) or not repository:
        raise ValueError("项目 Profile 缺少 wiki_repository")
    return repository


def ensure_wiki(product_root, station):
    """按工位绑定的项目 Profile 显式准备共享 Wiki；不隐式更新已有副本。"""
    repository = wiki_repository(product_root, station)
    binding = load_json(station_artifact_path(station, Path(STATE_DIRECTORY) / "station.json"), "工位绑定")
    return shared_repositories.run(product_root, repository, "ensure", binding["source_pool"])


def owned_artifacts(station, tree=None):
    if tree is None:
        with StationDirectory(station) as opened:
            return owned_artifacts(station, opened)
    init_relative = Path(STATE_DIRECTORY) / "init.json"
    init_path = tree.path(init_relative)
    document = tree.read_json(init_relative, "工位初始化清单")
    if document.get("schema_version") not in (1, 2) or not isinstance(document.get("artifacts"), list):
        raise ValueError("工位初始化清单结构无效：%s" % init_path)
    artifacts = {}
    for item in document["artifacts"]:
        if not isinstance(item, dict):
            raise ValueError("工位初始化清单包含无效产物")
        path = item.get("path")
        kind = item.get("kind", "file")
        if not isinstance(path, str) or kind not in ("file", "symlink"):
            raise ValueError("工位初始化清单包含无效产物")
        if kind == "file":
            checksum = item.get("sha256")
            if not isinstance(checksum, str):
                raise ValueError("工位初始化清单包含无效产物")
            record = {"kind": "file", "sha256": checksum}
        else:
            target = item.get("target")
            if not isinstance(target, str) or not target or Path(target).is_absolute():
                raise ValueError("工位初始化清单包含无效 Skill 接线")
            record = {"kind": "symlink", "target": target}
        relative = Path(path)
        if relative.is_absolute() or not relative.parts or any(part == ".." for part in relative.parts):
            raise ValueError("工位初始化清单产物越界：%s" % path)
        if path in artifacts:
            raise ValueError("工位初始化清单存在重复产物：%s" % path)
        artifacts[path] = record
    return artifacts


def detach_preflight(product_root, station, purge=False, tree=None):
    if tree is None:
        with StationDirectory(station) as opened:
            return detach_preflight(product_root, station, purge=purge, tree=opened)
    require_tracked(product_root, station, tree)
    artifacts = owned_artifacts(station, tree)
    deletable = []
    for relative, recorded in artifacts.items():
        path = tree.path(relative)
        if not tree.exists(relative):
            continue
        if recorded["kind"] == "symlink":
            if not tree.is_symlink(relative) or tree.readlink(relative) != recorded["target"]:
                continue  # 修改过的接线保留，由注销结果提示。
        elif (
            not tree.is_file(relative)
            or tree.is_symlink(relative)
            or hashlib.sha256(tree.read_text(relative).encode("utf-8")).hexdigest()
            != recorded["sha256"]
        ):
            continue  # 用户修改不授予删除权，也不阻止独立解绑。
        deletable.append(relative)
    state_root = station_artifact_path(station, STATE_DIRECTORY)
    require_station_can_adopt(product_root, station)
    current = task_store.read_current(station)
    if current["current"] is not None:
        raise ValueError("工位仍被任务占用，必须先归档并释放或清理，不能解绑")
    from workflow import jira_backfill, jira_coordination
    jira_backfill.require_no_pending(station)
    if jira_coordination.pending(station):
        raise ValueError("旧 Jira 协调写入结果尚未核实；清理可完成，注销前先原生回读并 coordination retire，保留恢复线索")
    from workflow import station_cleanup
    if station_cleanup.pending_corrections(station):
        raise ValueError('清理成果更正尚未回读；先收尾，注销不能删除唯一同步线索')
    operation_path = state_root / "operation.json"
    if operation_path.exists():
        if operation_path.is_symlink():
            raise ValueError("操作状态不能是符号链接")
        operation = station_operation.read(station)
        if operation.get("status") != "done":
            raise ValueError("工位仍有未完成操作，不能解绑")
    allowed = {"station.json", "init.json", "current-task.json", "operation.json",
               "events.jsonl", "git-ref-cache-v2.json",
               "git-ref-cache-v2.json.lock"}
    for path in state_root.iterdir():
        if path.name == "operation-data" and path.is_dir() and not path.is_symlink():
            continue
        if path.name not in allowed or path.is_symlink() or not path.is_file():
            continue  # 未知状态保留，不纳入受管删除范围。
    from workflow import station_layout
    runtime_root = station_layout.station_name(station, "task-runtime")
    if not tree.is_dir(runtime_root) or tree.is_symlink(runtime_root):
        raise ValueError("runtime 目录缺失或不安全，拒绝解绑")
    return deletable, 0


def remove_empty_parents(paths, tree):
    parents = {Path(item).parent for item in paths if Path(item).parent.parts}
    for path in sorted(parents, key=lambda item: len(item.parts), reverse=True):
        while path.parts:
            if not tree.rmdir_cached(path):
                break
            path = path.parent


def detach(product_root, station, purge=False, allow_product_lifecycle=False):
    station = Path(station).resolve()
    lock = task_store.task_state_lock(
        station, execution=False, allow_product_lifecycle=allow_product_lifecycle
    )
    with lock:
        load_registry(product_root)  # 注销前核实登记；不在已删除工位接线后才发现清单不可用。
        with StationDirectory(station) as tree:
            # purge 必须在持有工位状态目录锁后重新预检；命令展示阶段的预检
            # 只用于人工确认，不能作为删除事务的证据。
            deletable, _ = detach_preflight(
                product_root, station, purge=purge, tree=tree
            )
            # 注销只收尾本地空闲工位，仍核验本地执行者，不重新取得 Jira 任务。
            from workflow import execution
            execution.enter(station, coordination=False)
            from workflow import jira_backfill
            jira_backfill.clear(station)
            for relative in deletable:
                tree.unlink(relative)

            for name in ("current-task.json", "operation.json", "events.jsonl",
                         "git-ref-cache-v2.json", "git-ref-cache-v2.json.lock"):
                relative = Path(STATE_DIRECTORY) / name
                if tree.exists(relative) and tree.is_file(relative) and not tree.is_symlink(relative):
                    tree.unlink(relative)
            blobs = station / STATE_DIRECTORY / 'operation-data'
            if blobs.is_dir() and not blobs.is_symlink():
                from workflow import engineering_baseline
                for blob in blobs.iterdir():
                    try:
                        if (not blob.is_symlink() and blob.is_file() and blob.suffix == '.json'
                                and engineering_baseline.digest(json.loads(blob.read_text())) == blob.stem):
                            tree.unlink(Path(STATE_DIRECTORY) / 'operation-data' / blob.name)
                    except (OSError, ValueError):
                        continue
                tree.rmdir_cached(Path(STATE_DIRECTORY) / 'operation-data')
            for relative in (
                Path(STATE_DIRECTORY) / "init.json",
                Path(STATE_DIRECTORY) / "station.json",
            ):
                tree.unlink(relative, missing_ok=True)

            remove_empty_parents(deletable, tree)
            tree.rmdir_cached(STATE_DIRECTORY)
        unregister(product_root, station)


class _null_context:
    def __enter__(self):
        return None

    def __exit__(self, _type, _value, _traceback):
        return False


def station_info(station, product_root, registered, version):
    """瞬时只读观察；接管方仍须持锁复核。"""
    return station_snapshot(station, product_root, registered, version)[0]


def station_snapshot(station, product_root, registered, version, *, independent=False):
    """只在进程内复用同一次核验的任务及操作，命令行仍仅返回摘要。"""
    station = Path(station).resolve()
    with StationDirectory(station) as tree:
        require_tracked(product_root, station, tree)
        binding = tree.read_json(Path(STATE_DIRECTORY) / "station.json", "工位绑定")
        if tree.is_symlink(Path(STATE_DIRECTORY) / "init.json"):
            raise ValueError("工位初始化记录不能是链接")
        epoch = require_station_can_adopt(product_root, station)
        operation = station_operation.read(station)
        state = task_store.read_current(station)
        current = state["current"]
        control = state.get("execution_control")
        execution.validate(control)
        other_executor = bool(control and (independent or control["session_id"] != os.environ.get(execution.SESSION_ENV)))
    pending = None
    if operation and operation["status"] != "done":
        pending = {key: operation[key] for key in ("operation_id", "kind", "status", "run_id")}
    task = None if current is None else {"issue_key": current["issue_key"], "run_id": current["run_id"],
                                        "status": current["outcome"], "stage": current["stage"]}
    info = {"station": str(station), "station_id": binding["station_id"],
            "product_root": binding["product_root"], "product_version": version,
            "project": binding["project"], "agents": binding["agents"],
            "source_pool": binding["source_pool"], "station_state_epoch": epoch,
            "registered": registered, "task": task, "pending_operation": pending,
            "claimed_by_other_session": other_executor,
            "available_for_takeover": registered and current is None and pending is None and not other_executor}
    return info, current, operation


def disk_usage(path):
    # du -P 按目录分配块统计，不跟随链接；写时复制与共享池不可跨行相加。
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return {"status": "missing"}
    except OSError:
        return {"status": "unreadable"}
    if not stat.S_ISDIR(mode):
        return {"status": "invalid"}
    result = subprocess.run(["du", "-skx", str(path)], capture_output=True)
    if result.returncode or not result.stdout.split() or not result.stdout.split()[0].isdigit():
        return {"status": "unreadable"}
    return {"status": "measured", "allocated_kib": int(result.stdout.split()[0])}


def command_status(args, product_root):
    station = Path(args.station).resolve()
    registered = str(station) in load_registry(product_root)
    info = station_info(station, product_root, registered, describe(product_root, allow_dirty=True))
    task = info["task"]
    if args.disk_usage:
        info["disk_usage"] = {
            role: disk_usage(station / station_layout.name(role, product_root))
            for role in ("repositories", "task-runtime")}
        info["disk_usage"]["shared_source_pool"] = disk_usage(Path(info["source_pool"]))

    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return
    rows = [("工位", info["station"]), ("工位标识", info["station_id"]),
                         ("绑定应用", info["product_root"]), ("应用版本", info["product_version"]),
                         ("项目", info["project"]), ("Agent", ",".join(info["agents"])),
                         ("源码池", info["source_pool"]), ("状态代际", info["station_state_epoch"]),
                         ("登记", "已登记" if info["registered"] else "未登记")]
    if task is None:
        rows.append(("当前任务", "无（空闲）" if info["available_for_takeover"] else "无（不可分配）"))
    else:
        rows.extend((("当前任务", task["issue_key"]), ("运行", task["run_id"]),
                     ("状态", task["status"]), ("阶段", task["stage"])))
    if info["pending_operation"]:
        rows.append(("在途操作", info["pending_operation"]["operation_id"]))
    if info["claimed_by_other_session"]:
        rows.append(("执行占用", "其它会话"))
    if args.disk_usage:
        for role, usage in info["disk_usage"].items():
            rows.append((role, str(usage.get("allocated_kib")) + " KiB" if usage["status"] == "measured" else usage["status"]))
    # 固定标签由中文和 ASCII 构成；中文占两个终端列，不能用字符数补齐。
    def label_width(label):
        return sum(1 if ord(char) < 128 else 2 for char in label)
    width = max(label_width(label) for label, _ in rows)
    for label, value in rows:
        print("%s%s : %s" % (label, " " * (width - label_width(label)), value))


def command_list(args, product_root):
    stations = load_registry(product_root)
    if args.json:
        version = describe(product_root, allow_dirty=True)
        rows = []
        for item in stations:
            state, reason = binding_status(product_root, item)
            if state == "tracked" and str(Path(item).resolve()) != item:
                reason = "登记路径已漂移"
            elif state == "tracked":
                try:
                    rows.append(station_info(item, product_root, True, version))
                    continue
                except (ValueError, OSError, KeyError, TypeError, AttributeError):
                    reason = "兼容性或任务操作记录无法核验；请对该工位单独运行 status"
            rows.append({"station": item, "available_for_takeover": False,
                         "reason": reason})
        print(json.dumps(rows, ensure_ascii=False))
        return
    if not stations:
        print("没有已登记工位")
        return
    print("已登记工位：")
    for item in stations:
        status, reason = binding_status(product_root, item)
        print("- %s：%s（%s）" % (item, status, reason))


def command_prune(args, product_root):
    targets = select_targets(args, product_root)
    removable, details = [], {}
    for station in targets:
        status, reason = binding_status(product_root, station)
        details[str(station)] = reason
        state = station / STATE_DIRECTORY
        if status in ("missing", "rebound") or (
            status == "invalid" and not state.exists()
        ):
            removable.append(station)
    show_targets("prune", removable, details)
    if not removable:
        return
    confirm(args)
    for station in removable:
        unregister(product_root, station)
    print("[AgenticOps][工位管理][完成] 已注销 %s 个无法跟踪的工位。" % len(removable))


def command_refresh(args, product_root, action):
    targets = select_targets(args, product_root)
    for station in targets:
        require_tracked(product_root, station)
    show_targets(action, targets)
    if args.all:
        confirm(args)
    prepared_wikis = set()
    for station in targets:
        print("[AgenticOps][修复][进行] 刷新工位：%s" % station, file=sys.stderr)
        refresh(product_root, station)
        if getattr(args, "ensure_wiki", False):
            repository = wiki_repository(product_root, station)
            binding = load_json(station_artifact_path(station, Path(STATE_DIRECTORY) / "station.json"), "工位绑定")
            key = (repository, binding["source_pool"])
            if key not in prepared_wikis:
                result = shared_repositories.run(product_root, repository, "ensure", binding["source_pool"])
                print("[AgenticOps][Wiki准备][完成] Wiki 已就绪：%s（%s）" % (result["repository"], result["path"]))
                prepared_wikis.add(key)

    print("[AgenticOps][修复][完成] 已修复 %s 个工位" % len(targets))


def command_detach(args, product_root, purge=False):
    if purge and args.all:
        raise ValueError("station purge 不支持 --all；请逐个工位明确确认")
    targets = select_targets(args, product_root)
    details = {}
    for station in targets:
        require_tracked(product_root, station)
        require_station_can_adopt(product_root, station)
        details[str(station)] = "任务清理完成后移除接线和绑定；注销不代替清理，也不删除 source/config"
    show_targets("purge" if purge else "detach", targets, details)
    confirm(args)
    for station in targets:
        task = task_store.read_task(station)
        previous = station_operation.read(station)
        if task or previous and previous['status'] != 'done':
            raise ValueError('工位仍有任务或未完成操作；先沿原操作完成归档/清理，再注销，不自动扩大源码删除范围')
        # 注销之前展示仍被保留的实际对象，归档缺项不影响解绑。
        deletable, _ = detach_preflight(product_root, station, purge=purge)
        owned = owned_artifacts(station)
        retained = [name for name in owned if name not in deletable and (station / name).exists()]
        retained.extend(str(path.relative_to(station)) for path in (station / 'runtime').iterdir())
        if retained:
            print(json.dumps({'station': str(station), 'retained': retained}, ensure_ascii=False))
        detach(product_root, station, purge=purge, allow_product_lifecycle=args.lifecycle_held)
        remaining_state = station / STATE_DIRECTORY
        if remaining_state.is_dir():
            print(json.dumps({'station': str(station), 'retained_state': [str(p.relative_to(station)) for p in remaining_state.iterdir()]}, ensure_ascii=False))
    for station in targets:
        if str(station) in load_registry(product_root) or (station / '.agenticops/station.json').exists():
            raise ValueError('受管注销结果未核验：' + str(station))
    print('[AgenticOps][工位管理][完成] 已%s %s 个工位；保留 source/config、未知残留与正式档案，工程目录未删除。' % ('注销' if purge else '解绑', len(targets)))


def command_pending(args, product_root):
    pending = []
    for item in load_registry(product_root):
        station = Path(item)
        if binding_status(product_root, station)[0] != "tracked":
            continue
        try:
            document = load_json(
                station_artifact_path(
                    station, Path(STATE_DIRECTORY) / "init.json"
                ),
                "工位初始化清单",
            )
        except ValueError:
            pending.append(station)
            continue
        if document.get("product_ref") != args.product_ref:
            pending.append(station)
    if pending:
        print("[AgenticOps][更新][警告] 检测到 %s 个已知工位待刷新；请执行 agenticops station repair --all，或在使用时执行 start。" % len(pending), file=sys.stderr)


def configured_git_name():
    try:
        result = subprocess.run(
            ["git", "config", "--global", "--get", "user.name"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("无法读取全局 Git user.name；请配置后重试") from error
    if result.returncode != 0:
        raise ValueError(
            "当前机器未配置全局 Git user.name；请先执行 git config --global user.name <合法 Git 提交用户名>，再重试。该值会一次性保存，"
            "用于稳定生成并恢复任务工作分支"
        )
    return task_store.validate_git_name(result.stdout.strip()), "git_global_user_name"


def command_identity(args, product_root):
    station = Path(args.station).resolve()
    require_tracked(product_root, station)
    with task_store.task_state_lock(station, execution=False):
        identity = None
        envelope = task_store.read_current(station)
        if envelope["current"] is not None or envelope.get("execution_control") is not None:
            from workflow import execution
            identity = execution.enter(station)
        current = task_store.read_task(station)
        if current and current.get("task_repositories"):
            raise ValueError("当前任务已登记修改仓库，不能变更 git_name")
        path = station_artifact_path(station, Path(STATE_DIRECTORY) / "station.json")
        document = load_json(path, "工位配置")
        existing = document.get("branch_identity")
        if existing is not None:
            name = task_store.station_git_name(station)
            print("[AgenticOps][身份配置][完成] 工位 git_name 已配置：%s" % name)
            return
        name, source = configured_git_name()
        document["branch_identity"] = {
            "schema_version": 1,
            "git_name": name,
            "source": source,
        }
        task_store._write_json_atomic(path, document)
        if identity is not None:
            execution.touch(station, identity)
    print("[AgenticOps][身份配置][完成] 工位 git_name 已配置：%s" % name)


def parser():
    class StrictArgumentParser(argparse.ArgumentParser):
        def __init__(self, *args, **kwargs):
            kwargs["allow_abbrev"] = False
            super().__init__(*args, **kwargs)

    result = StrictArgumentParser(description=__doc__)
    result.add_argument("--product-root", required=True)
    result.add_argument("--lifecycle-held", action="store_true", help=argparse.SUPPRESS)
    commands = result.add_subparsers(dest="command", required=True)
    commands.add_parser("initialize")
    commands.add_parser("register").add_argument("--station", required=True)
    commands.add_parser("pending").add_argument("--product-ref", required=True)
    commands.add_parser("list").add_argument("--json", action="store_true", help="逐工位查询当前任务、在途操作与可接管状态")
    status = commands.add_parser("status", help="只读查看工位、绑定应用和当前任务基本信息")
    status.add_argument("--station", required=True)
    status.add_argument("--json", action="store_true", help="输出基本信息 JSON，不展开任务事实或秘密")
    status.add_argument("--disk-usage", action="store_true", help="额外扫描源码、运行目录和共享源码池的分配块")
    identity = commands.add_parser("identity")
    identity.add_argument("--station", required=True)
    for name in ("prune", "repair", "purge"):
        command = commands.add_parser(name)
        target = command.add_mutually_exclusive_group(required=True)
        target.add_argument("--station")
        target.add_argument("--all", action="store_true")
        command.add_argument("--yes", action="store_true", help="非交互环境确认已展示的目标列表")
        if name == "repair":
            command.add_argument("--ensure-wiki", action="store_true", help="显式准备项目共享 Wiki；不在初始化或接管时自动执行")
    wiki = commands.add_parser("ensure-wiki")
    wiki.add_argument("--station", required=True)
    return result


def main():
    args = parser().parse_args()
    product_root = Path(args.product_root).resolve()
    try:
        if args.lifecycle_held:
            require_lifecycle_owner(product_root)
        if args.command == "initialize":
            initialize_registry(product_root)
        elif args.command == "register":
            register(product_root, args.station)
        elif args.command == "pending":
            command_pending(args, product_root)
        elif args.command == "list":
            command_list(args, product_root)
        elif args.command == "status":
            command_status(args, product_root)
        elif args.command == "identity":
            command_identity(args, product_root)
        elif args.command == "prune":
            command_prune(args, product_root)
        elif args.command == "repair":
            command_refresh(args, product_root, "repair")
        elif args.command == "ensure-wiki":
            result = ensure_wiki(product_root, Path(args.station).resolve())
            print("[AgenticOps][Wiki准备][完成] Wiki 已就绪：%s（%s）" % (result["repository"], result["path"]))
        elif args.command == "purge":
            command_detach(args, product_root, purge=True)
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print("[AgenticOps][工位管理][失败] %s（退出码=2）" % error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

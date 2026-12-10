#!/usr/bin/env python3
"""单任务工位状态；所属数据的读取、校验、受控格式修补与恢复材料回收。"""
from __future__ import annotations
import copy
import json
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from functools import wraps
from pathlib import Path
import fcntl

ISSUE_KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$")
LEGACY_RUN_ID_PATTERN = re.compile(r"^run-[a-z0-9][a-z0-9-]*$")
CURRENT_RUN_ID_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*-[0-9a-f]{8}$")
PREVIOUS_RUN_ID_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*-[0-9a-f]{8}-[0-9a-f]{8}$")
RUN_ID_PATTERN = re.compile(r"^(?:run-[a-z0-9][a-z0-9-]*|[A-Z][A-Z0-9_]*-[1-9][0-9]*-[0-9a-f]{8}(?:-[0-9a-f]{8})?)$")
INTERACTION_NAME_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*(?:\.(?:json|jsonl|log|md|txt))?$")
_held_locks = threading.local()

def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")

def station_path(base):
    return Path(base).resolve()

def state_path(base):
    return station_path(base) / ".agenticops"

def validate_issue_key(value):
    value = str(value or "").strip().upper()
    if not ISSUE_KEY_PATTERN.fullmatch(value):
        raise ValueError("Jira issue key 格式无效")
    return value


def timestamp_hex(seconds=None):
    """返回固定 8 位的 Unix 秒级 HEX；超出无符号 32 位范围时拒绝生成。"""
    if seconds is None:
        seconds = int(time.time())
    if type(seconds) is not int or not 0 <= seconds <= 0xFFFFFFFF:
        raise ValueError("秒级时间戳超出 8 位 HEX 可表示范围")
    return "%08x" % seconds


def new_run_id(issue_key, seconds=None):
    return "%s-%s" % (validate_issue_key(issue_key), timestamp_hex(seconds))


def validate_run_id_from_value(run_id):
    if not isinstance(run_id, str) or not RUN_ID_PATTERN.fullmatch(run_id):
        raise ValueError("run_id 格式无效")
    return run_id


def validate_run_id(issue_key, run_id):
    issue = validate_issue_key(issue_key)
    validate_run_id_from_value(run_id)
    if (CURRENT_RUN_ID_PATTERN.fullmatch(run_id) or PREVIOUS_RUN_ID_PATTERN.fullmatch(run_id)) and not run_id.startswith(issue + "-"):
        raise ValueError("run_id 与 Jira issue key 不一致")
    return run_id


def validate_git_name(value):
    if not isinstance(value, str) or "/" in value:
        raise ValueError("git_name 必须是合法的单段 Git 分支前缀")
    from workflow import engineering_baseline
    try:
        engineering_baseline.ref_name(value)
    except ValueError as error:
        raise ValueError("git_name 必须是合法的单段 Git 分支前缀") from error
    return value


def station_git_name(base):
    path = state_path(base) / "station.json"
    if path.is_symlink():
        raise ValueError("工位配置不能是符号链接")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError("工位配置无法读取") from error
    identity = document.get("branch_identity")
    if not isinstance(identity, dict):
        raise ValueError(
            "工位未配置 git_name；请执行 agenticops station identity --station <目录> "
            "。它会读取全局 Git user.name 并一次性保存，用于稳定生成任务工作分支，避免恢复时受机器配置变化影响"
        )
    if set(identity) != {"schema_version", "git_name", "source"} or identity.get("schema_version") != 1:
        raise ValueError("工位 git_name 配置结构无效")
    if identity.get("source") != "git_global_user_name":
        raise ValueError("工位 git_name 配置来源无效")
    return validate_git_name(identity.get("git_name"))


def generated_work_branch(base, task):
    return "%s/%s" % (station_git_name(base), validate_run_id(task["issue_key"], task["run_id"]))

def current_path(base):
    return state_path(base) / "current-task.json"

def withdrawn_repositories(task):
    """撤回状态由已提交的 replan 事件派生，后续修订保留原记录。"""
    return {name: dict(row, decision_ref=event["decision_ref"])
            for event in task.get("history", []) if event.get("event") == "replan"
            for name, row in event.get("withdrawn", {}).items()}


def active_item_dependencies(task):
    retired = withdrawn_repositories(task)
    return {key: names for key, names in task.get("replan", {}).get("item_dependencies", {}).items()
            if not retired.keys() & names}


def replan_evidence_boundary(event):
    if event.get("evidence_boundary_pending"):
        return None
    if event.get("ts"):
        return event["ts"]
    if event.get("withdrawal_readbacks"):
        return max((row["observed_at"] for row in event["withdrawal_readbacks"].values()), key=datetime.fromisoformat)
    return None


def validate_current(document):
    """校验既有持久合同，不补字段、不推进阶段，也不访问外部事实。"""
    from workflow import engineering_baseline, quality_contract
    try:
        quality_contract.validate(document, "task-state.schema.json")
    except ValueError as error:
        raise ValueError("工位状态结构无效：%s；先用 task.py data inspect 查看所属合同和差异，Agent 核实并经研发确认后沿 data preview/apply 修补，不手改阶段或 PASS" % error) from error
    from workflow import execution
    execution.validate(document.get("execution_control"))
    from workflow import jira_coordination
    jira_coordination.validate(document.get("jira_coordination"))
    current = document["current"]
    if current is None:
        return document
    if validate_issue_key(current["issue_key"]) != current["issue_key"]:
        raise ValueError("当前任务身份无效")
    validate_run_id(current["issue_key"], current["run_id"])
    baseline = current["engineering_baseline"]
    if baseline["status"] == "frozen":
        engineering_baseline.validate_task_repositories(baseline, current["task_repositories"])
        withdrawn = withdrawn_repositories(current)
        if withdrawn:
            if withdrawn.keys() & current["task_repositories"].keys():
                raise ValueError("已撤回仓库不能同时登记为当前任务仓库")
            engineering_baseline.validate_task_repositories(baseline, {name: row["binding"] for name, row in withdrawn.items()})
    elif current["task_repositories"]:
        raise ValueError("任务仓库必须引用冻结工程基线")
    return document

def read_current(base):
    path = current_path(base)
    if state_path(base).is_symlink():
        raise ValueError("工位状态目录不能是符号链接")
    if any((state_path(base) / name).exists() or (state_path(base) / name).is_symlink() for name in ("tasks", "worktrees")):
        raise ValueError("旧工位必须使用原版本受控解绑并重建")
    if path.is_symlink():
        raise ValueError("当前状态不能是符号链接")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError("当前工位状态缺失或无法读取") from error
    return validate_current(document)

def initialize_current(base):
    if current_path(base).exists():
        return read_current(base)
    if any((state_path(base) / name).exists() for name in ("tasks", "worktrees")):
        raise ValueError("不能在线迁移旧任务")
    value = {"schema_version": 1, "revision": 0, "current": None}
    _write_json_atomic(current_path(base), value)
    return value

def compare_and_set(base, expected_revision, current):
    before = read_current(base)
    if type(expected_revision) is not int or before["revision"] != expected_revision:
        raise ValueError("工位 revision 已变化：expected=%s actual=%s；请读取 task.py status，不使用质量日志 revision" % (expected_revision, before["revision"]))
    value = {"schema_version": 1, "revision": expected_revision + 1, "current": copy.deepcopy(current)}
    if "execution_control" in before:
        value["execution_control"] = copy.deepcopy(before["execution_control"])
    if "jira_coordination" in before:
        value["jira_coordination"] = copy.deepcopy(before["jira_coordination"])
    validate_current(value)
    _write_json_atomic(current_path(base), value)
    return value

def read_task(base, issue_key=None):
    value = read_current(base)
    task = value["current"]
    if task is None:
        return None
    if issue_key is not None and validate_issue_key(issue_key) != task["issue_key"]:
        raise ValueError("请求任务不是当前任务")
    task = copy.deepcopy(task)
    task["_revision"] = value["revision"]
    # 现有质量工具消费的字段视图，不再持久化第二份仓库基线或 worktree 状态。
    entries = task.get("engineering_baseline", {}).get("repositories", {})
    repositories = []
    for name, binding in task.get("task_repositories", {}).items():
        if name not in entries:
            raise ValueError("任务仓库不属于冻结工程基线")
        entry = entries[name]
        observation = binding.get("observation") or {}
        results = observation.get("results", {})
        if not isinstance(results, dict):
            raise ValueError("任务仓库 observation.results 必须是对象")
        from workflow.project_rules import canonical_repository_endpoint
        repositories.append({
            "repository": name, "authorized_endpoint": canonical_repository_endpoint(entry["origin"]),
            "base_branch": binding["target_branch"], "base_sha": entry["commit_sha"],
            "work_branch": binding["work_branch"], "approved_scope": "\n".join(binding["approved_scope"]),
            "verification_method": binding["verification_method"],
            "catalog_digest": binding["baseline_entry_digest"],
            "worktree": ({"path": str(station_path(base) / entry["path"]), "status": "prepared"}
                         if task.get("source_prepared") else None),
            "pull_request": results.get("pull_request"), "ci": results.get("ci"),
        })
    task["repositories"] = repositories
    return task

def write_task(base, task):
    value = copy.deepcopy(task)
    expected = value.pop("_revision", None)
    repositories = value.pop("repositories", [])
    for row in repositories:
        binding = value.get("task_repositories", {}).get(row["repository"])
        if binding is None:
            raise ValueError("必须先登记 task_repositories，不能写入旧仓库清单")
        observation = binding.get("observation") or {}
        observation["results"] = {"pull_request": row.get("pull_request"), "ci": row.get("ci")}
        binding["observation"] = observation
    before = read_current(base)
    current = before["current"]
    if current is not None:
        if (current["issue_key"], current["run_id"]) != (value["issue_key"], value["run_id"]):
            raise ValueError("工位已占用，禁止覆盖当前任务")
        if expected is None:
            raise ValueError("写入缺少预期 revision")
    elif expected is None:
        expected = before["revision"]
    result = compare_and_set(base, expected, value)
    task["_revision"] = result["revision"]

def task_path(base, issue_key):
    validate_issue_key(issue_key)
    return current_path(base)

def task_directory(base, issue_key):
    resolve_issue(base, issue_key)
    return state_path(base) / "evidence"

def authorization_path(base, issue_key):
    resolve_issue(base, issue_key)
    return state_path(base) / "authorization.json"

def events_path(base, issue_key):
    return task_directory(base, issue_key) / "events.jsonl"

def ci_path(base, issue_key, pr):
    return task_directory(base, issue_key) / ("ci-%s.json" % pr)

def interaction_directory(base, issue_key, run_id):
    check_expected_run(base, issue_key, run_id)
    return task_directory(base, issue_key) / "interactions"

def prepare_interaction_directory(base, issue_key, run_id, create=False, require=False):
    directory = interaction_directory(base, issue_key, run_id)
    for path in (directory.parent, directory):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError("交互目录必须为真实目录")
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
    if require and not directory.is_dir():
        raise ValueError("交互目录缺失")
    return directory

def interaction_path(base, issue_key, run_id, name, create=False):
    if not isinstance(name, str) or not INTERACTION_NAME_PATTERN.fullmatch(name):
        raise ValueError("交互文件名无效")
    path = prepare_interaction_directory(base, issue_key, run_id, create=create, require=create) / name
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("交互文件不是普通文件")
    return path

def station_project(base):
    from workflow import project_rules
    return project_rules.project_from_station(base)

def _write_json_atomic(path, document):
    path = Path(path)
    if path.is_symlink():
        raise ValueError("不能覆盖符号链接状态")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        parent = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)

def _active_product_lifecycle(product_root):
    lock = Path(product_root).resolve() / ".local" / "lifecycle.lock"
    if not lock.is_dir():
        return None
    try:
        owner_text = (lock / "owner").read_text(encoding="utf-8").strip()
        owner = int(owner_text)
    except (OSError, ValueError):
        return "unknown"
    try:
        os.kill(owner, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    try:
        operation = (lock / "operation").read_text(encoding="utf-8").strip()
    except OSError:
        operation = "unknown"
    return operation or "unknown"


def _require_station_epoch_supported(base, product_root):
    """只允许当前产品 epoch 的已初始化工位写入。"""
    from workflow import station_context
    return station_context.require_epoch(base, product_root)


@contextmanager
def task_state_lock(
    base,
    allow_product_lifecycle=False,
    allow_incompatible_station=False,
    execution=True,
    refresh_activity=True,
    ownership=True,
):
    """持有工位状态目录锁，并在获得锁后重新核验工位绑定。

    任务事实必须只写入项目工位。使用 ``.agenticops`` 目录自身作为锁对象，
    可使普通任务写入不依赖 Product Root 的 ``.local``，同时让 purge 在删除状态
    目录前与所有任务写入互斥。
    """
    base = station_path(base)
    held = getattr(_held_locks, "stations", None)
    if held is None:
        held = _held_locks.stations = {}
    # 仅同一进程、同一线程的嵌套 Workflow 调用复用锁；线程/进程间仍互斥。
    lock_key = (os.getpid(), str(base))
    if lock_key in held:
        if execution and not held[lock_key]:
            raise ValueError("只读工位锁内不能执行受管写入")
        yield
        return
    state_root = state_path(base)
    binding_path = state_root / "station.json"
    if state_root.is_symlink() or binding_path.is_symlink():
        raise ValueError("工位状态目录与绑定不能是符号链接")
    from workflow import station_context
    try:
        binding = station_context.read_binding(base)
    except ValueError as error:
        raise ValueError("工位绑定无法读取：%s" % error) from error
    product_root = binding.get("product_root")
    if not isinstance(product_root, str) or not product_root:
        raise ValueError("工位绑定缺少 product_root")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        descriptor = os.open(str(state_root), flags)
    except OSError as error:
        raise ValueError("工位状态目录无法加锁：%s" % error) from error
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            opened = os.fstat(descriptor)
            try:
                current_directory = os.stat(state_root)
            except OSError as error:
                raise ValueError("获得任务状态锁后工位状态目录无法读取：%s" % error) from error
            if (opened.st_dev, opened.st_ino) != (current_directory.st_dev, current_directory.st_ino):
                raise ValueError("获得任务状态锁后工位状态目录已替换，拒绝继续")
            try:
                current = station_context.read_binding(base)
            except ValueError as error:
                raise ValueError("获得任务状态锁后工位绑定无法读取：%s" % error) from error
            current_root = current.get("product_root")
            if (current != binding or state_root.is_symlink() or binding_path.is_symlink()
                    or not isinstance(current_root, str) or Path(current_root).resolve() != Path(product_root).resolve()):
                raise ValueError("获得任务状态锁后工位绑定已变化，拒绝继续")
            lifecycle = _active_product_lifecycle(current_root)
            if lifecycle and not allow_product_lifecycle:
                raise ValueError(
                    "Product Root 正在执行生命周期操作，任务状态暂不可变更：%s"
                    % lifecycle
                )
            if not allow_incompatible_station:
                _require_station_epoch_supported(base, current_root)
            from workflow import execution as execution_control
            identity = execution_control.enter(base, coordination=ownership) if execution else None
            held[lock_key] = execution
            try:
                yield
                if identity is not None and refresh_activity:
                    execution_control.touch(base, identity)
            finally:
                del held[lock_key]
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


@contextmanager
def task_run_lock(base, issue_key, refresh_activity=True, execution=True, ownership=True):
    validate_issue_key(issue_key)
    with task_state_lock(base, refresh_activity=refresh_activity, execution=execution, ownership=ownership):
        yield



def check_expected_run(base, issue_key, expected_run_id):
    if not expected_run_id:
        raise ValueError("状态变更需要 --expected-run-id")
    task = read_task(base, issue_key)
    if task is None or task["run_id"] != expected_run_id:
        raise ValueError("任务 run 已变化，拒绝旧请求")
    return task

def require_development(base, task):
    if task.get("archive_ref") or task.get("outcome") in ("completed", "interrupted"):
        raise ValueError("任务已归档或终止，只允许释放或清理")
    path = state_path(base) / "operation.json"
    if path.exists() and json.loads(path.read_text()).get("status") != "done":
        raise ValueError("工位有未完成操作，请先恢复")

def task_mutation(function):
    @wraps(function)
    def locked(args):
        with task_state_lock(args.dir, refresh_activity=False):
            issue = resolve_issue(args.dir, args.issue_key)
            task = check_expected_run(args.dir, issue, getattr(args, "expected_run_id", None))
            require_development(args.dir, task)
            args.issue_key = issue
            result = function(args)
            if result == 0:
                from workflow import execution
                execution.touch(args.dir, execution.session_id())
            return result
    return locked

def registered_issues(base, statuses=None):
    task = read_task(base)
    if task is None:
        return []
    status = "completed" if task.get("outcome") == "completed" else "active"
    return [task["issue_key"]] if not statuses or status in statuses else []

def resolve_issue(base, issue_key=None):
    task = read_task(base, issue_key)
    if task is None:
        raise ValueError("工位没有当前任务，请先接管")
    return task["issue_key"]

def resolve_active_issue(base, issue_key=None):
    task = read_task(base, issue_key)
    if task is None:
        raise ValueError("工位没有当前任务")
    require_development(base, task)
    return task["issue_key"]

def task_status(base, issue_key):
    task = read_task(base, issue_key)
    if task is None:
        raise ValueError("工位没有当前任务")
    return "completed" if task.get("outcome") == "completed" else "active"

def set_status(base, issue_key, status):
    if status != "completed":
        raise ValueError("不再支持激活/停用多任务；请归档后释放或清理")
    task = read_task(base, issue_key)
    task["outcome"] = "completed"
    write_task(base, task)


def inspect_data(base):
    """任务模块的依赖诊断；不修补，不授予执行权。"""
    import hashlib
    from workflow import station_context
    with task_state_lock(base, execution=False):
        path = current_path(base)
        if path.is_symlink() or not path.is_file():
            raise ValueError('任务数据必须为普通文件')
        raw = path.read_bytes()
        document = station_context.read_object(path, '任务数据')
        try:
            validate_current(document)
            differences = []
        except ValueError as error:
            differences = [str(error)]
        return {'owner': 'workflow.task_store', 'contract': 'contracts/task-state.schema.json',
                'source_digest': hashlib.sha256(raw).hexdigest(), 'source_version': document.get('schema_version'),
                'compatible': not differences, 'differences': differences, 'document': document,
                'guidance': '先读取任务依赖描述与项目事实，准备字段对应分析；研发确认后由 task.py data apply 应用，不能改阶段值、授权或 PASS'}


def preview_data_repair(base, request):
    """只做任务字段的保值改名与格式版本采用，业务缺项走所属现役入口。"""
    from workflow import quality_contract, engineering_baseline
    if (not isinstance(request, dict) or set(request) != {'source_digest', 'renames', 'analysis_ref'}
            or not isinstance(request['analysis_ref'], str) or not request['analysis_ref'].strip()
            or not isinstance(request['renames'], dict)):
        raise ValueError('修补输入需要 source_digest、renames 和项目事实分析来源 analysis_ref')
    report = inspect_data(base)
    if report['source_digest'] != request['source_digest']:
        raise ValueError('任务数据已变化；重新读取差异，不能覆盖新现场')
    document = copy.deepcopy(report['document'])
    if type(document.get('schema_version')) is not int or document['schema_version'] < 1:
        raise ValueError('原格式版本含义不明，先核实原合同，不能猜测')
    contract = json.loads((quality_contract.ROOT / 'task-state.schema.json').read_text(encoding='utf-8'))
    fields = contract['properties']['current']['properties']
    current = document.get('current')
    renames = request['renames']
    if any(not isinstance(key, str) or not isinstance(value, str) for key, value in renames.items()):
        raise ValueError('字段对应必须是名称到名称')
    if len(set(renames.values())) != len(renames):
        raise ValueError('多个字段不能覆盖同一目标')
    for old, new in renames.items():
        if (not isinstance(old, str) or not isinstance(new, str) or not isinstance(current, dict)
                or old in fields or old not in current or new not in fields or new in current):
            raise ValueError('只允许未识别旧字段保值改名为缺失的任务字段，不覆盖已有事实')
        current[new] = current.pop(old)
    document['schema_version'] = contract['properties']['schema_version']['const']
    validate_current(document)
    result = {'source_digest': report['source_digest'], 'request': request,
              'contract_digest': engineering_baseline.digest(contract), 'candidate': document}
    result['proposal_digest'] = engineering_baseline.digest(result)
    return result


def apply_data_repair(base, request, proposal_digest, decision_ref, writers_stopped=False):
    """研发确认后 CAS 应用；保留原件，原 run/op 和执行占用不变。"""
    from workflow import execution, station_context
    if not writers_stopped or not isinstance(decision_ref, str) or not decision_ref.strip():
        raise ValueError('修补需研发确认差异的 decision_ref 及真实停写声明')
    identity = execution.session_id()
    source_digest = request.get('source_digest') if isinstance(request, dict) else None
    if not isinstance(source_digest, str) or not re.fullmatch('[0-9a-f]{64}', source_digest):
        raise ValueError('原数据摘要无效')
    with task_state_lock(base, execution=False):
        if current_path(base).is_symlink() or not current_path(base).is_file():
            raise ValueError('任务数据必须为普通文件')
        directory = state_path(base) / 'task-state-backups'
        if directory.is_symlink() or directory.exists() and not directory.is_dir():
            raise ValueError('任务修补备份目录异常，保留现场')
        backup = directory / (source_digest + '.json')
        if backup.exists() or backup.is_symlink():
            if backup.is_symlink():
                raise ValueError('任务修补备份不能是符号链接')
            receipt = station_context.read_object(backup, '任务修补备份')
            current = station_context.read_object(current_path(base), '任务数据')
            if (receipt.get('proposal_digest') == proposal_digest and receipt.get('request') == request
                    and current == receipt.get('candidate')):
                validate_current(current)
                return {'status': 'already_applied', 'backup': str(backup), 'proposal_digest': proposal_digest}
        preview = preview_data_repair(base, request)
        if preview['proposal_digest'] != proposal_digest:
            raise ValueError('修补候选或依赖合同变化，重新展示并确认')
        raw = current_path(base).read_text(encoding='utf-8')
        if json.loads(raw) == preview['candidate']:
            return {'status': 'unchanged', 'proposal_digest': proposal_digest}
        directory.mkdir(mode=0o700, exist_ok=True)
        receipt = dict(preview, original=raw, decision_ref=decision_ref, repairer_session=identity)
        if backup.exists():
            saved = station_context.read_object(backup, '任务修补备份')
            if any(saved.get(key) != receipt[key] for key in ('original', 'request', 'candidate', 'proposal_digest')):
                raise ValueError('原数据已有不同修补备份，核实原操作，不能覆盖')
        else:
            _write_json_atomic(backup, receipt)
        # 同一工位锁保护原件与候选，版本切换另由产品共享租约保护。
        _write_json_atomic(current_path(base), preview['candidate'])
        validate_current(read_current(base))
        return {'status': 'applied', 'backup': str(backup), 'proposal_digest': proposal_digest}


def clear_data_backups(base):
    """清理编排只调用任务模块接口，不解释修补文件。调用者须持工位锁。"""
    directory = state_path(base) / 'task-state-backups'
    if directory.is_symlink() or directory.exists() and not directory.is_dir():
        raise ValueError('任务修补备份目录异常')
    if not directory.exists():
        return
    paths = list(directory.iterdir())
    if any(path.is_symlink() or not path.is_file() or not re.fullmatch('[0-9a-f]{64}\\.json', path.name) for path in paths):
        raise ValueError('任务修补备份有未知内容，先核实保全')
    for path in paths:
        path.unlink()
    directory.rmdir()


def data_command(args):
    if args.data_action == 'inspect':
        result = inspect_data(args.dir)
    else:
        from workflow import station_context
        request = station_context.read_object(args.input, '修补输入')
        if args.data_action == 'preview':
            with task_state_lock(args.dir, execution=False):
                result = preview_data_repair(args.dir, request)
        else:
            result = apply_data_repair(args.dir, request, args.proposal_digest, args.decision_ref, args.writers_stopped)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0

"""按原安装登记就地选位。只读查询不授予写权限，不保留第二份任务或工位清单。"""
from contextlib import contextmanager
import fcntl
import hashlib
import stat
import os
from pathlib import Path

from bootstrap import product_state, product_version, station_compatibility, station_registry
from workflow import execution, project_rules, station_context, station_layout, task_store


def _registry(root):
    path = station_registry.registry_path(root)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("工位登记或其目录不能是链接")
    return station_compatibility.load_station_registry(root, required=True)


def _identity(site, issue, issue_id=None):
    if not isinstance(site, str) or not site.rstrip("/"):
        raise ValueError("工位缺少 Jira 站点")
    if issue_id is not None and not str(issue_id).isdigit():
        raise ValueError("工位 Jira 任务 ID 无效")
    return site.rstrip("/").lower(), task_store.validate_issue_key(issue), str(issue_id) if issue_id is not None else ""


def _matches(left, right):
    # 任务更换编号时保留稳定 ID；旧资料无 ID 或同编号的 ID 矛盾时保守按编号拦截。
    return left[0] == right[0] and (left[1] == right[1] or bool(left[2]) and left[2] == right[2])


def operation_issue(operation):
    """清理收尾已移除 exit_task 时只认合同规定的含票号运行编号。"""
    key = operation["request"].get("issue_key") or (operation.get("exit_task") or {}).get("issue_key")
    run = operation["run_id"]
    if not key and operation["kind"] == "clean":
        if task_store.CURRENT_RUN_ID_PATTERN.fullmatch(run):
            key = run.rsplit("-", 1)[0]
        elif task_store.PREVIOUS_RUN_ID_PATTERN.fullmatch(run):
            key = run.rsplit("-", 2)[0]
    if key:
        key = task_store.validate_issue_key(key)
        task_store.validate_run_id(key, run)
    return key


def session_target(row, issue_key):
    """导航时保留已有运行，尚无 current 时绑定原接管、清理或补录操作。"""
    target = {"issue_key": issue_key, "run_id": (row["task"] or {}).get("run_id")}
    if not row["task"] or row["task"]["issue_key"] != issue_key:
        pending = row["pending_operation"]
        if pending and pending.get("issue_key") == issue_key:
            target.update(run_id=pending["run_id"], operation_id=pending["operation_id"])
        else:
            for item in row["pending_writes"]:
                if item["issue_key"] == issue_key and item.get("operation_id"):
                    target.update(operation_id=item["operation_id"], run_id=item.get("run_id"))
                    break
    return target


def corrections(operation):
    """原操作及后续保留的更正回执均按独立操作号、原运行核对。"""
    if operation:
        rows = [{"operation_id": operation["operation_id"], "run_id": operation["run_id"],
                 "result": operation.get("cleanup_result", {})}, *operation.get("retained_results", [])]
        for row in rows:
            correction = row["result"].get("progress_correction")
            if correction:
                yield row["operation_id"], row["run_id"], correction


def _details(info, task, operation, site):
    """只投影可恢复的身份，不返回原生请求、确认材料或工位中的任务正文。"""
    from workflow import jira_backfill, jira_coordination, jira_worklog
    identities, pending = set(), []
    legacy = jira_coordination.state(info["station"])
    if not legacy.get("retired") and (legacy["entries"] or legacy["proof"]):
        info["available_for_takeover"] = False
        info["coordination_required"] = True
        for entry in legacy["entries"].values():
            if not entry["pending"]:
                continue
            packet = entry["packet"]
            if packet["station_id"] != info["station_id"]:
                raise ValueError("旧协调记录与工位身份不符，请核实原写入")
            identities.add(_identity(packet["site"], packet["issue_key"], packet["issue_id"]))
            pending.append({"kind": "coordination", "issue_key": packet["issue_key"],
                            "next_step": "coordination retire"})
    if not task:
        # 独立接管预检可能在创建运行前中断。只展示工时来源，不伪造接管。
        for segment in jira_worklog.all_pending(info["station"]):
            key = segment["issue_key"]
            if segment["status"] in ("active", "intent"):
                identities.add(_identity(site, key, segment.get("issue_id")))
            pending.append({"kind": "worklog", "issue_key": key, "status": segment["status"],
                            "next_step": "jira_worklog.py status"})
    if task:
        facts = task["facts"]
        snapshot = facts.get("jira_snapshot") or {}
        bound = (facts.get("jira_routing") or {}).get("issue_id") or snapshot.get("issue", {}).get("id")
        identities.add(_identity(snapshot.get("site", site), task["issue_key"], bound))
    if info["pending_operation"]:
        request = operation["request"]
        key = operation_issue(operation)
        if key:
            snapshot = request.get("jira_snapshot") or {}
            identities.add(_identity(snapshot.get("site", site), key, snapshot.get("issue", {}).get("id")))
            info["pending_operation"]["issue_key"] = key
        elif operation["kind"] == "takeover":
            raise ValueError("接管意图缺少任务身份")
    for item in jira_backfill.load(info["station"])["operations"].values():
        if item["status"] == "intent":
            request = item["request"]
            identities.add(_identity(request["site"], request["issue_key"], request["issue_id"]))
            pending.append({"operation_id": item["operation_id"], "kind": jira_backfill.operation_kind(item),
                            "issue_key": request["issue_key"], "next_step": jira_backfill.operation_status(item)["next_step"]})
    for operation_id, run_id, correction in corrections(operation):
        if correction.get("status") == "pending":
            key = correction["packet"]["issue_key"]
            identities.add(_identity(correction["site"], key))
            pending.append({"operation_id": operation_id, "kind": "progress_correction", "issue_key": key,
                            "run_id": run_id})
    if any(item[0] != site.rstrip("/").lower() for item in identities):
        raise ValueError("原任务或操作与当前项目的 Jira 站点不一致")
    info["pending_writes"] = pending
    if pending:
        info["available_for_takeover"] = False
    return identities


def _observe(root, version=None, current_ref=None):
    rows, problems, by_id, sites = [], [], {}, {}
    for entry in _registry(root):
        try:
            path = Path(entry)
            if not path.is_absolute() or str(path.resolve(strict=True)) != entry:
                raise ValueError("登记路径已漂移")
            info, task, operation = station_registry.station_snapshot(path, root, True, version, independent=True)
            if info["station"] != entry:
                raise ValueError("读取期间工位路径变化")
            by_id.setdefault(info["station_id"], []).append(entry)
            project = info["project"]
            if project not in sites:
                sites[project] = project_rules.load_profile(root, project)["jira"]["site"]
            identities = _details(info, task, operation, sites[project])
            if current_ref:
                info["project_session_open"] = session_open(path)
                if info["project_session_open"]:
                    info["available_for_takeover"] = False
                info["has_sources"] = _has_sources(path / station_layout.name("repositories", root))
                init = station_context.read_object(path / ".agenticops/init.json", "工位接线")
                info["needs_refresh"] = init.get("product_ref") != current_ref
            rows.append((info, identities))
        except (OSError, RuntimeError, ValueError, KeyError, AttributeError, TypeError) as error:
            problems.append({"station": entry, "reason": str(error)})
    duplicates = {path for paths in by_id.values() if len(paths) > 1 for path in paths}
    if duplicates:
        problems.extend({"station": path, "reason": "工位身份重复，请核对原件"} for path in sorted(duplicates))
        rows = [row for row in rows if row[0]["station"] not in duplicates]
    return rows, problems


def recheck_launch(root, project, original, key):
    """已持工位目录锁。核实从选位到启动间是否有新归属或交接变化。"""
    site = project_rules.load_profile(root, project)["jira"]["site"]
    rows, problems = _observe(root)
    target = _identity(site, key)
    owners = [info["station"] for info, items in rows if any(_matches(item, target) for item in items)]
    row = next((info for info, _ in rows if info["station"] == original["station"]), None)
    fields = ("station_id", "project", "product_root", "agents", "task", "pending_operation",
              "pending_writes", "claimed_by_other_session", "available_for_takeover")
    if (problems or not row or any(row[field] != original[field] for field in fields)
            or owners != ([] if original["available_for_takeover"] else [row["station"]])):
        raise ValueError("选位后工位或任务归属已变化，请重新查询再启动")


@contextmanager
def issue_slot(root, site, key, *, launch=False):
    """按站点与票号锁定一字节，填补启动到首次写入之间的空档。文件不存任务信息。"""
    path = Path(root) / ".local/project-sessions.lock"
    if path.parent.is_symlink():
        raise ValueError("项目会话锁目录异常")
    flags = (os.O_RDWR | os.O_CREAT) if launch else os.O_RDONLY
    try:
        fd = os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600)
    except FileNotFoundError:
        if launch:
            raise
        yield True  # 只读查询不创建文件。
        return
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise ValueError("项目会话锁文件异常")
        name = "\n".join(_identity(site, key)[:2])
        offset = int.from_bytes(hashlib.sha256(name.encode()).digest()[:7], "big")
        try:
            mode = fcntl.LOCK_EX if launch else fcntl.LOCK_SH
            fcntl.lockf(fd, mode | fcntl.LOCK_NB, 1, offset)
        except (BlockingIOError, PermissionError):
            if launch:
                raise ValueError(f"{key} 已在项目会话中启动，请回到原会话") from None
            yield False
            return
        if not os.path.samestat(opened, path.lstat()):
            raise ValueError("项目会话锁文件已变化，请核实原会话")
        yield True
    finally:
        os.close(fd)


def session_open(path):
    """仅观察受管项目启动器的目录锁。真实接管归属始终按工位和 Jira 核实。"""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


def _has_sources(path):
    # 仅用于排序，源码身份和洁净度仍由接管预检核实。
    if path.is_symlink() or path.exists() and not path.is_dir():
        raise ValueError("工位源码目录不安全")
    if not path.exists():
        return False
    with os.scandir(path) as entries:
        return next(entries, None) is not None


def select(product_root, project, issue_key=None, *, agent=None, preferred_agents=()):
    """展示同项目可核实现场。整体登记缺失或损坏时不能用空列表代替。"""
    root = Path(product_root).resolve()
    profile = project_rules.load_profile(root, project)
    product = product_state.load(root)
    if product["mode"] != "installed":
        raise ValueError("项目选位需要从已安装产品查询")
    if issue_key is not None:
        issue_key = task_store.validate_issue_key(issue_key)
        project_rules.validate_project_issue(profile, issue_key)
    version = product_version.describe(root, allow_dirty=True)
    rows, problems = _observe(root, version, product["current_ref"])
    stations = [info for info, _ in rows if info["project"] == project]
    result = {"project": project, "issue_key": issue_key, "status": "overview",
              "station": None, "stations": stations, "problems": problems}
    if issue_key is None:
        return result
    target = _identity(profile["jira"]["site"], issue_key)
    owners = [info for info, items in rows if any(_matches(item, target) for item in items)]
    if len(owners) > 1 or any(info["project"] != project for info in owners):
        result.update(status="conflict")
    elif problems:
        result.update(status="unverified")
    elif owners:
        result.update(status="resume", station=owners[0]["station"])
    else:
        with issue_slot(root, target[0], issue_key) as free:
            if not free:
                result.update(status="session_open", handoff=f"{issue_key} 已在项目会话中启动，请回到原会话")
                return result
        candidates = [row for row in stations if row["available_for_takeover"]
                      and (agent is None or agent in row["agents"])]
        if candidates:
            first = min(candidates, key=lambda row: (not any(name in preferred_agents for name in row["agents"]),
                                                     not row["has_sources"], row["needs_refresh"]))
            result.update(status="available", station=first["station"])
        else:
            result.update(status="unavailable")
    return result


@contextmanager
def dispatch(base, issue_key, issue_id=None):
    """持目标工位锁后进入。短时串行复查至意图可见，期间不访问网络、不等待其它工位锁。"""
    execution.require_target(base, issue_key)
    base = Path(base).resolve()
    root, project = project_rules.station_context(base)
    path = product_state.state_path(root)
    # 未装配的源码规则根没有共享产品实例。绝不将已安装产品的登记丢失解释成空闲。
    if path.is_file():
        source = product_state.load(root)["mode"] == "source"
    elif (root / "agenticops").exists() and not (root / ".agentic-ops-source").is_file():
        raise ValueError("缺少原安装产品记录，请核实安装和工位登记")
    else:
        source = (root / ".agentic-ops-source").is_file() or not station_registry.registry_path(root).exists()
    if source:
        yield (str(base),)
        return
    profile = project_rules.load_profile(root, project)
    target = _identity(profile["jira"]["site"], issue_key, issue_id)
    project_rules.validate_project_issue(profile, target[1])
    with station_registry.registry_lock(root):
        if task_store._active_product_lifecycle(root):
            raise ValueError("安装正在维护，请复核工位后重试")
        rows, problems = _observe(root)
        if problems:
            raise ValueError("工位归属待核实，不能分派写入：%s（%s）" %
                             (problems[0]["station"], problems[0]["reason"]))
        if not any(info["station"] == str(base) and info["project"] == project for info, _ in rows):
            raise ValueError("当前工位未登记或绑定不符，请核实原安装和工位")
        for info, identities in rows:
            for item in identities:
                if not _matches(item, target):
                    continue
                if info["station"] != str(base):
                    raise ValueError("同一 Jira 任务已有运行或未结操作，请返回原工位核验归属和交接：" + info["station"])
                if item[1] != target[1] or item[2] and target[2] and item[2] != target[2]:
                    raise ValueError("任务编号或 Jira 任务 ID 与原工位不符，请核对原操作")
        yield tuple(info["station"] for info, _ in rows)


def require_owner(base, issue_key, issue_id):
    """原运行或操作已持久化，恢复时重新检查旧版并存现场，不重放请求。"""
    with dispatch(base, issue_key, issue_id):
        pass

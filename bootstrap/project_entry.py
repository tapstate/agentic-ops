#!/usr/bin/env python3
"""安装绑定的无任务项目入口。目录只放接线，工位状态按需读取。"""
from __future__ import annotations

if __name__ == "__main__" and not globals().get("_AO_PRODUCT_ENTRY"):
    from pathlib import Path as _AoPath
    _ao_loader = _AoPath(__file__).resolve().parents[1] / "bootstrap/product_access.py"
    _ao_namespace = {"__file__": str(_ao_loader), "_AO_LOADER_SOURCE": _ao_loader.read_bytes()}
    exec(compile(_ao_namespace["_AO_LOADER_SOURCE"], str(_ao_loader), "exec"), _ao_namespace)
    raise SystemExit(_ao_namespace["python_entry"](__file__))

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bootstrap import agent_registry, installation_update, product_access, product_state, render
from bootstrap.project_paths import MARKER, config_file, configured, location, require_separate
from bootstrap.station_compatibility import load_station_registry
from bootstrap.station_paths import StationDirectory
from workflow import project_rules, station_context


def command(root, action, project, *extra):
    return shlex.join([str(root / "agenticops"), "project", action, "--project", project, *extra])


def default_location(profile, project):
    override = os.environ.get("AGENTIC_OPS_PROJECT_DIR")
    name = profile.get("entry_directory", project)
    if not isinstance(name, str) or Path(name).name != name or name in ("", ".", ".."):
        raise ValueError("项目默认目录名称无效")
    return location(override or str(Path.home() / "AgentProjects" / name))


def validate_location(root, path):
    location(str(path))
    config = product_state.load(root)
    if config["mode"] != "installed":
        raise ValueError("请从已安装的产品入口打开项目")
    reserved = {root, Path(config["source_pool"]).resolve()}
    for item in load_station_registry(root, required=True):
        station = Path(item)
        if not station.is_absolute():
            raise ValueError("登记工位路径异常")
        reserved.add(station.resolve())
        if station.is_dir() and station.resolve() == station:
            try:
                binding = station_context.read_binding(station)
            except (ValueError, OSError):
                continue  # 失效登记仍排除该路径，由查询单独报告。
            reserved.add(Path(binding["source_pool"]).resolve())
    if any(path.is_relative_to(base) or base.is_relative_to(path) for base in reserved):
        raise ValueError("入口不能与产品安装、源码池或业务工位重叠")
    for parent in (path, *path.parents):
        if any((parent / mark).exists() for mark in (".git", ".agenticops", ".agentic-ops-source",
                                                     ".local/product.json")):
            raise ValueError("不能在仓库、安装或业务工位中创建项目入口")
        if parent != path and (parent / MARKER).exists():
            raise ValueError("不能嵌套项目入口")


def artifacts(root, project, path):
    selected, manifests = agent_registry.select(root)
    files, _ = render.expected_artifacts(root, path, project, selected, manifests)
    del files["agenticops"]  # 工位脚本要求 station.json，项目目录没有此身份。
    guide = render.rendered_content(root, project, "adapters/project/AGENTS.md")
    for action in ("open", "status", "prepare"):
        guide = guide.replace("__PROJECT_" + action.upper() + "__",
                              "`" + command(root, action, project, "--json") + "`")
    files["AGENTS.md"] = render.file_artifact(guide)
    return files


def observed(tree, target):
    if tree.is_symlink(target):
        return render.symlink_artifact(tree.readlink(target))
    if tree.is_file(target):
        return render.artifact_record(render.file_artifact(tree.read_text(target)))
    raise ValueError("接线目标不是文件：" + target)


def wire(root, project, path, tree, refresh):
    identity = {"schema_version": 1, "project": project, "product_root": str(root), "directory": str(path)}
    previous = {}
    if tree.exists(MARKER):
        if not tree.is_file(MARKER):
            raise ValueError("入口绑定文件异常")
        record = tree.read_json(MARKER, "入口绑定")
        if not isinstance(record, dict) or any(record.get(k) != v for k, v in identity.items()):
            raise ValueError("项目目录已绑定其它安装、项目或路径")
        previous = record.get("artifacts")
        if not isinstance(previous, dict):
            raise ValueError("入口接线清单损坏，请保留现场")
    elif not refresh or tree.names():
        raise ValueError("首次使用只接受已确认的空目录，不能覆盖现有内容")
    files = artifacts(root, project, path)
    expected = {k: render.artifact_record(v) for k, v in files.items()}
    changed = []
    for target, desired in expected.items():
        if tree.exists(target):
            actual = observed(tree, target)
            if actual == desired:
                continue
            if actual != previous.get(target) or desired["kind"] == "symlink":
                raise ValueError("入口文件被改动，请保留现场并核对：" + target)
        changed.append(target)
    if set(previous) - set(expected):
        raise ValueError("项目接线包含已退役的内容，请另选空目录并确认")
    marker = dict(identity, artifacts=expected, product_ref=render.product_ref(root))
    if not refresh:
        if changed or record != marker:
            raise ValueError("项目接线待刷新，请执行 " + command(root, "open", project))
        return
    if not tree.exists(MARKER):
        tree.write_json_atomic(MARKER, marker)
    for target in changed:
        item = files[target]
        if item["kind"] == "symlink":
            tree.symlink(item["target"], target)
        else:
            tree.write_text_atomic(target, item["content"])
    if changed or tree.read_json(MARKER, "入口绑定") != marker:
        tree.write_json_atomic(MARKER, marker)
    if any(observed(tree, name) != val for name, val in expected.items()):
        raise ValueError("项目入口回读不一致")


def prepare(root, project, path, previous, confirmed):
    # 确认在锁外等待；落盘前重新读取绑定并核查路径及占用。
    with installation_update.lifecycle_lock(root, "project-open"):
        saved = configured(root, project)
        if saved != previous and saved != path:
            raise ValueError("另一个会话已变更入口位置，请重新查看")
        if path != saved and not confirmed:
            raise ValueError("首次使用或变更位置需要明确确认目录")
        validate_location(root, path)
        with StationDirectory("/") as fs:
            with fs.subdirectory(path.relative_to("/"), create=confirmed) as tree:
                tree.lock_directory()
                if not confirmed and not tree.exists(MARKER):
                    raise ValueError("已选目录缺少绑定，不能自动创建")
                wire(root, project, path, tree, refresh=True)
        if saved != path:
            with StationDirectory(root) as install:
                install.write_json_atomic(config_file(project), {
                    "schema_version": 1, "project": project, "directory": str(path)})
        if configured(root, project) != path:
            raise ValueError("项目入口保存后回读不一致")


def describe_stations(data):
    for row in data["stations"]:
        labels = [", ".join(row["agents"])]
        if row["task"]:
            labels.append(row["task"]["issue_key"])
        if row["pending_operation"]:
            operation = row["pending_operation"]
            labels.append("未结操作 " + operation["kind"] + " " + operation.get("issue_key", ""))
        for item in row["pending_writes"]:
            labels.append("待核实 " + item["issue_key"] + " " + item["kind"] + " " + item.get("next_step", ""))
        if row.get("coordination_required"):
            labels.append("旧协调记录待核实")
        if row["project_session_open"]:
            labels.append("项目会话已打开")
        if row["needs_refresh"]:
            labels.append("接线待刷新")
        if row["available_for_takeover"]:
            labels.append("候选")
        elif len(labels) == 1:
            labels.append("占用或待核实")
        print(f"  {row['station']}  " + " · ".join(labels))
    for item in data["problems"]:
        print(f"  {item['station']}  待核实：{item['reason']}")


def next_station(root, project, directory):
    """只使用独立的新路径，不把空的旧目录当成可以重用的工位。"""
    parent = Path.home() / "AgentStations"
    if parent.is_relative_to(directory) or (parent.exists() and not parent.is_dir()):
        return None
    for number in range(1, 101):
        candidate = parent / f"{project}-{number}"
        if candidate.exists() or candidate.is_symlink() or directory.is_relative_to(candidate):
            continue
        try:
            validate_location(root, candidate)
            require_separate(root, candidate, product_state.load(root)["source_pool"])
        except (OSError, ValueError):
            return None
        return candidate
    return None


def station_actions(root, project, station):
    cli = str(root / "agenticops")
    return [[cli, "station", "init", "--station", str(station), "--project", project],
            [cli, "station", "doctor", "--station", str(station)]]


def run_station_actions(root, path, station, actions):
    for argv in actions:
        run = subprocess.run(argv, cwd=path, stdout=subprocess.PIPE, text=True,
                             pass_fds=product_access.child_fds(root))
        if run.returncode:
            raise ValueError(f"工位 {argv[2]} 未通过，暂不打开 {station}，请保留现场并核实原登记和接线")


def prepare_station(root, project, path, issue, agent, tree):
    """仅为已确认的入口按需接线。串行复查与初始化，退出后仍须在启动及写入时复查。"""
    from workflow import project_selection
    tree.lock_directory(wait=True)
    if configured(root, project) != path:
        raise ValueError("项目目录已变更，请从当前入口重新查询")
    wire(root, project, path, tree, refresh=False)
    current = project_selection.select(root, project, issue, agent=agent)
    if current["station"]:
        row = next(item for item in current["stations"] if item["station"] == current["station"])
        if row["project_session_open"] or row["claimed_by_other_session"]:
            return current
        # 桌面端可能直接打开目录，不会经过 station start 的接线刷新。
        station = row["station"]
        with StationDirectory(station) as selected:
            try:
                selected.lock_directory()
            except BlockingIOError as error:
                raise ValueError("工位正在使用，请重新准备本票") from error
            project_selection.recheck_launch(root, project, row, current["issue_key"])
            checks = ["repair", "doctor"] if row["needs_refresh"] else ["doctor"]
            run_station_actions(root, path, station, [
                [str(root / "agenticops"), "station", action, "--station", station] for action in checks])
            row["needs_refresh"] = False
        return current
    if current["status"] != "unavailable":
        return current
    candidate = next_station(root, project, path)
    if not candidate:
        raise ValueError("没有可安全新建的工位路径，请核实 AgentStations 目录或指定独立空目录")
    # 已有路径、链接或初始化中断都不覆盖，也不在失败后连续换目录尝试。
    with StationDirectory("/") as fs:
        relative = candidate.relative_to("/")
        fs.create_directory(relative)
        with fs.subdirectory(relative) as fresh:
            if fresh.names():
                raise ValueError("新目录已被使用，请重新核实：" + str(candidate))
            run_station_actions(root, path, candidate, station_actions(root, project, candidate))
    result = project_selection.select(root, project, issue, agent=agent)
    if result["station"] and result["station"] != str(candidate):
        raise ValueError(f"已初始化 {candidate}，选位结果已变化，请重新准备本票并核实原工位")
    result["initialized_station"] = str(candidate)
    return result


def target_digest(data, row, agent):
    """只用来检测启动目标变化，不承担权限或身份认证。"""
    fields = ("station", "station_id", "agents", "task", "pending_operation", "pending_writes",
              "claimed_by_other_session")
    selection = {key: data[key] for key in ("project", "product_root", "product_ref", "directory", "issue_key")}
    selection.update(agent=agent, binding={key: row[key] for key in fields})
    return hashlib.sha256(json.dumps(selection, sort_keys=True).encode()).hexdigest()


def describe_worker(data, row, agent):
    """交给宿主的独立启动请求。项目对话不产生或持有工位执行身份。"""
    station = row["station"]
    binding = station_context.read_binding(station)
    if binding["station_id"] != row["station_id"]:
        raise ValueError("工位身份已变化，请重新准备")
    if not binding.get("branch_identity"):
        data["configuration"] = {"missing": "git_name", "needed_for": "创建工作分支",
                                 "command": shlex.join([str(ROOT / "agenticops"), "station", "identity",
                                                        "--station", station])}
    if row["claimed_by_other_session"]:
        data["handoff"] = "原工位仍有执行归属，请先回原会话核实停写和交接：" + station
        return
    if not data["start_commands"]:
        return
    use = agent if agent in row["agents"] else None
    if not use:
        return
    data["worker"] = {"cwd": station, "station_id": row["station_id"], "agent": use,
                      "issue_key": data["issue_key"], "start_command": data["start_commands"][0],
                      "requires": ["isolated_workspace", "independent_session", "interactive_terminal",
                                   "station_instructions", "reply_to_origin"]}


def confirm(root, project, path, data):
    print(f"安装 {root} · 项目 {project} · 发现 {len(data['stations'])} 个已登记工位（保留原路径）")
    describe_stations(data)
    while True:
        print(f"统一项目目录 {path}")
        answer = input("输入 y 确认使用此目录，输入绝对路径更改位置，直接回车稍后设置 > ").strip()
        if not answer or answer.lower() in ("n", "no"):
            return None
        if answer.lower() in ("y", "yes"):
            return path
        path = location(answer)
        validate_location(root, path)


def show(data, machine):
    if machine:
        print(json.dumps(data, ensure_ascii=False))
        return
    print(f"项目 {data['project']} · 安装 {data['product_root']} · 提交 {data['product_ref'][:12]}")
    print(f"统一项目目录 {data['directory']}")
    describe_stations(data)
    if data.get("station_commands"):
        print("可等待原工位，或经授权在独立目录新增工位并检查：")
        for invocation in data["station_commands"]:
            print(invocation)
    if data.get("handoff"):
        print(data["handoff"])
    if data.get("configuration"):
        print("创建工作分支前需核实 Git user.name，配置后执行 " + data["configuration"]["command"])
    if data.get("confirmation_command"):
        print("未创建或变更入口。确认使用此目录后执行：" + data["confirmation_command"])
    elif data["status"] == "session_open":
        return  # 已在 handoff 中给出本票的接续指引。
    elif data["issue_key"]:
        label = {"conflict": "归属冲突", "unverified": "登记待核实", "resume": "原工位",
                 "available": "候选工位", "unavailable": "没有空闲工位"}
        print(data["issue_key"], label[data["status"]], data["station"] or ("请等待或核对可用工位" if data["status"] == "unavailable" else "请先核实原工位"))
        for invocation in data.get("start_commands", []):
            print("独立终端接续：" + invocation)
    elif data["entry_ready"]:
        print("入口接线已核验。请在客户端打开上述目录，新建会话。")
        for invocation in data.get("start_commands", []):
            print("或从交互终端启动：" + invocation)
    else:
        print("项目入口尚未启用。")


def launch(root, project, agent, path, data, current_ref, target_ref):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("请从外部交互终端启动独立会话")
    if bool(current_ref) != bool(target_ref) or (current_ref and not data["issue_key"]):
        raise ValueError("继续使用原版本需指定票号及检查时的原、目标提交")
    _, manifests = agent_registry.select(root, [agent])
    spec = manifests[agent]["launch"]
    if spec["mode"] != "command":
        raise ValueError(spec["message"])
    if not shutil.which(spec["command"]):
        raise ValueError("当前终端找不到命令，请核实客户端安装和 PATH：" + spec["command"])
    env = os.environ.copy()
    for key in ("AGENTICOPS_EXECUTION_ID", "AGENTICOPS_EXECUTOR", "AGENTICOPS_REQUESTED_ISSUE"):
        env.pop(key, None)
    env["AGENTICOPS_PROJECT_TARGET"] = "{}"
    if data["issue_key"]:
        if not data["station"]:
            raise ValueError(data.get("handoff", "暂不能分派，请先核实工位状态"))
        row = next(s for s in data["stations"] if s["station"] == data["station"])
        if agent not in row["agents"]:
            raise ValueError("原工位未接入该 Agent，请使用原会话或已接入的 Agent")
        # 票号只是导航。重新经过工位原生启动、身份分配与归属核验。
        env["AGENTICOPS_REQUESTED_ISSUE"] = data["issue_key"]
        target = {key: row[key] for key in ("station_id", "station", "product_root", "project")}
        from workflow import project_selection
        target.update(project_selection.session_target(row, data["issue_key"]))
        env["AGENTICOPS_PROJECT_TARGET"] = json.dumps(target)
        args = [str(root / "agenticops"), "station", "start", agent, "--station", row["station"]]
        if current_ref:
            args.extend(["--update-current-ref", current_ref, "--update-target-ref", target_ref])
    else:
        args = [spec["command"], *spec.get("arguments", [])]
    sys.stdout.flush()
    with ExitStack() as stack:
        if data["issue_key"]:
            site = project_rules.load_profile(root, project)["jira"]["site"]
            stack.enter_context(project_selection.issue_slot(root, site, data["issue_key"], launch=True))
            station = stack.enter_context(StationDirectory(row["station"]))
            try:
                station.lock_directory()
            except BlockingIOError as error:
                raise ValueError("工位已有项目会话，请返回该会话或重新选位") from error
            project_selection.recheck_launch(root, project, row, data["issue_key"])
        result = subprocess.run(args, env=env, cwd=path, pass_fds=product_access.child_fds(root))
    if result.returncode == 3 and data["issue_key"]:
        print("若要切换安装，请退出共享会话，按原工位启动指引核对版本及停写范围：" +
              shlex.join(args[:6]), file=sys.stderr)
    return result.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("open", "status", "prepare", "start"):
        sub = actions.add_parser(action, allow_abbrev=False)
        sub.add_argument("--project", required=True)
        if action == "open":
            sub.add_argument("--previous-path", help="预览时原有绑定，仅用于核对位置变更")
            sub.add_argument("--path", help="候选目录，指定路径不表示已确认")
            sub.add_argument("--confirm-path", help="明确确认预览中的完整绝对路径")
        else:
            sub.add_argument("--issue", required=action == "prepare")
            sub.add_argument("--agent", required=action in ("start", "prepare"))
        if action == "start":
            sub.add_argument("--expected-target", help="只启动本次准备后核实的工位与运行")
            sub.add_argument("--update-current-ref")
            sub.add_argument("--update-target-ref")
        else:
            sub.add_argument("--json", action="store_true")
    actions.add_parser("hint").add_argument("--station", required=True)
    args = parser.parse_args()
    if args.action in ("prepare", "start") and json.loads(os.environ.get("AGENTICOPS_PROJECT_TARGET", "{}")) != {}:
        raise ValueError("当前已在独立工位会话中，请从项目目录的独立对话准备或启动任务")
    product = product_state.load(ROOT)
    if product["mode"] != "installed":
        if args.action == "hint":
            return 0
        raise ValueError("请使用已安装的 AgenticOps 打开项目")
    if args.action == "hint":
        project = station_context.read_binding(Path(args.station).resolve())["project"]
        path = configured(ROOT, project)
        if path is None:
            path = default_location(project_rules.load_profile(ROOT, project), project)
            print(f"[AgenticOps][项目] 可选统一入口 {path}（确认前不创建）。")
        else:
            print(f"[AgenticOps][项目] 已选入口 {path}。")
        print("打开或刷新入口：" + command(ROOT, "open", project))
        return 0

    from workflow import project_selection
    project = args.project
    profile = project_rules.load_profile(ROOT, project)
    saved = configured(ROOT, project)
    path = location(args.path) if getattr(args, "path", None) is not None else saved or default_location(profile, project)
    agent = getattr(args, "agent", None)
    agents, manifests = agent_registry.select(ROOT, [agent] if agent else None)
    launchable = {name for name, manifest in manifests.items() if manifest["launch"]["mode"] == "command"
                  and shutil.which(manifest["launch"]["command"])}
    machine = getattr(args, "json", False)
    data = {}
    if args.action != "prepare":
        data = project_selection.select(ROOT, project, getattr(args, "issue", None), agent=agent,
                                        preferred_agents=launchable)
    data.update(product_root=str(ROOT), product_ref=product["current_ref"], entry_ready=False)
    if args.action == "open":
        validate_location(ROOT, path)
        confirmed = args.confirm_path is not None
        if confirmed and args.confirm_path != str(path):
            raise ValueError("确认路径与最终目录不符，请重新预览")
        if confirmed and path != saved and args.previous_path != (str(saved) if saved else None):
            raise ValueError("项目目录绑定与预览不符，请重新预览后确认")
        if not confirmed and (path != saved or not (path / MARKER).exists()):
            if machine or not sys.stdin.isatty() or not sys.stdout.isatty():
                data.update(directory=str(path), status="confirmation_required",
                            confirmation_command=command(ROOT, "open", project, "--path", str(path),
                                                         "--confirm-path", str(path),
                                                         *(["--previous-path", str(saved)] if saved else [])))
                show(data, machine)
                return 0
            path = confirm(ROOT, project, path, data)
            if path is None:
                print("已取消本次设置，原工位保持不变。")
                return 0
            confirmed = True
        prepare(ROOT, project, path, saved, confirmed)
        saved = path
    if saved:
        validate_location(ROOT, path)
        with StationDirectory("/") as fs, fs.subdirectory(path.relative_to("/")) as tree:
            if args.action == "prepare":
                data.update(prepare_station(ROOT, project, path, args.issue, agent, tree))
            else:
                wire(ROOT, project, path, tree, refresh=False)
        data["entry_ready"] = True
    elif args.action in ("start", "prepare"):
        raise ValueError("请先确认项目目录：" + command(ROOT, "open", project))
    data["directory"] = str(path)
    if args.action == "start" and args.expected_target is not None:
        row = next((s for s in data["stations"] if s["station"] == data["station"]), None)
        if not row or args.expected_target != target_digest(data, row, agent):
            if data["status"] == "session_open":
                raise ValueError(data["handoff"])
            raise ValueError("工位、版本或原任务已变化，请重新准备本票，不要复用旧启动命令")
    if saved and data["status"] == "unavailable" and not data["problems"]:
        candidate = next_station(ROOT, project, path)
        if candidate:
            data["station_commands"] = [shlex.join(argv) for argv in station_actions(ROOT, project, candidate)]
    if saved and data["station"]:
        row = next(s for s in data["stations"] if s["station"] == data["station"])
        if row["project_session_open"]:
            data["handoff"] = "请先返回该工位已打开的项目会话，交接前核实停写。"
            data["start_commands"] = []
        else:
            if agent and agent not in row["agents"]:
                data["handoff"] = "该票须回原工位，请使用已接入的 Agent：" + ", ".join(row["agents"])
            data["start_commands"] = [command(ROOT, "start", project, "--issue", data["issue_key"],
                                               "--agent", name, "--expected-target", target_digest(data, row, name))
                                      for name in row["agents"]
                                      if name in launchable and (name in agents or agent not in row["agents"])]
            if not data["start_commands"]:
                if args.action == "prepare":
                    data["handoff"] = ("当前终端没有匹配的启动命令。请优先回原会话，或用 " +
                                       ", ".join(row["agents"]) + " 打开 " + row["station"] +
                                       "，发送“继续 " + data["issue_key"] + "，先核实原运行与交接”。")
                else:
                    data["handoff"] = "当前终端没有匹配的启动命令。请先回原会话，或在执行前核实接线：" + command(
                        ROOT, "prepare", project, "--issue", data["issue_key"], "--agent", agent or row["agents"][0])
        if args.action == "prepare":
            describe_worker(data, row, agent)
    elif saved and not data["issue_key"]:
        data["start_commands"] = [command(ROOT, "start", project, "--agent", name) for name in agents
                                  if name in launchable]
    show(data, machine)
    if args.action == "start":
        return launch(ROOT, project, args.agent, path, data, args.update_current_ref, args.update_target_ref)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, EOFError, ValueError, RuntimeError) as error:
        print("[AgenticOps][项目] 暂不能完成操作，请保留原工位并核查：%s" % error, file=sys.stderr)
        raise SystemExit(2)

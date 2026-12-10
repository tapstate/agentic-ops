#!/usr/bin/env python3
"""AgenticOps CI 观察循环：按预算观察 PR 返回的检查，观察预算耗尽后保留身份并接续。

预算（与 agentic-ops development_change_v2 语义一致）：
  - 轮询间隔 15 秒
  - 5 分钟内检查未开始 -> 待继续观察（exit 5）
  - 开始后 10 分钟内未结束 -> 待继续观察（exit 5）
  - 失败归因和修复轮次由 failures.py 按任务 run 统一记录

退出码：0=所有返回的检查明确成功（不证明目标用例运行）；2=有失败检查（可进入修复流程）；3=需人工介入；4=参数/环境错误；5=本轮观察预算耗尽，保持待核验。

用法：
  python3 workflow/ci.py watch --issue-key TAP-123 --expected-run-id <当前-run-id> --repo owner/repo --pr 42 [--dir .]
  python3 workflow/ci.py status --issue-key TAP-123 --pr 42 [--dir .]

依赖 gh CLI（已登录）。判定逻辑与 gh 解耦，可单测（classify）。
"""
from __future__ import annotations

# 产品入口：先取得租约，再重新加载本版脚本；导入库模块不启动 CLI。
if __name__ == "__main__" and not globals().get("_AO_PRODUCT_ENTRY"):
    from pathlib import Path as _AoPath
    _ao_loader = _AoPath(__file__).resolve().parents[1] / "bootstrap/product_access.py"
    _ao_namespace = {"__file__": str(_ao_loader), "_AO_LOADER_SOURCE": _ao_loader.read_bytes()}
    exec(compile(_ao_namespace["_AO_LOADER_SOURCE"], str(_ao_loader), "exec"), _ao_namespace)
    raise SystemExit(_ao_namespace["python_entry"](__file__))


import argparse
import hashlib
import re
import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from workflow import task_store  # noqa: E402

POLL_INTERVAL = 15
START_TIMEOUT = 300
FINISH_TIMEOUT = 600

SUCCESS_STATES = {"SUCCESS"}
FAILURE_STATES = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}


def classify(checks):
    """只对明确成功返回 success；未知和跳过需要处置，不能证明用例通过。"""
    if not isinstance(checks, list):
        return "unknown", []
    if not checks:
        return "none", []
    failing = []
    pending = False
    unknown = False
    skipped = False
    for c in checks:
        if not isinstance(c, dict):
            unknown = True
            continue
        state = c.get("conclusion") or c.get("state") or ""
        status = c.get("status") or ""
        if not isinstance(state, str) or not isinstance(status, str):
            unknown = True
            continue
        state, status = state.upper(), status.upper()
        if state in FAILURE_STATES:
            failing.append(c.get("name") or c.get("context") or "unknown")
        elif status in ("QUEUED", "IN_PROGRESS", "PENDING", "WAITING"):
            pending = True
        elif state in SUCCESS_STATES:
            continue
        elif status in ("QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "") and not state:
            pending = True
        elif state in ("PENDING", "EXPECTED"):
            pending = True
        elif state in ("SKIPPED", "NEUTRAL"):
            skipped = True
        else:
            unknown = True
    if failing:
        return "failure", failing
    if pending:
        return "pending", []
    if unknown:
        return "unknown", []
    if skipped:
        return "skipped", []
    return "success", []


def identity(base, issue, repo, pr):
    task = task_store.read_task(base, issue)
    known = [r["repository"] for r in task.get("repositories", [])]
    if repo is None and len(known) == 1:
        repo = known[0]
    if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("CI 需要明确的 --repo owner/repo")
    if repo not in known:
        raise ValueError("CI 仓库不属于当前任务")
    if not re.fullmatch(r"[1-9][0-9]*", str(pr)):
        raise ValueError("PR 编号必须为正整数")
    return {"schema_version": 3, "issue_key": issue, "run_id": task["run_id"], "repository": repo, "pr": str(pr)}


def state_path(base, issue_key, pr, repo=None):
    key = identity(base, issue_key, repo, pr)
    return path_for_identity(base, key)


def path_for_identity(base, key):
    suffix = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:24]
    return task_store.task_directory(base, key["issue_key"]) / ("ci-%s.json" % suffix)


def _read_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("CI 状态 JSON 损坏，保留原文件") from error
    if not isinstance(state, dict):
        raise ValueError("CI 状态必须是 JSON 对象，保留原文件")
    if state.get("schema_version") != 3:
        raise ValueError("不支持的 CI 状态版本，保留原文件")
    if (type(state.get("revision")) is not int or state["revision"] < 0
            or not isinstance(state.get("history"), list)
            or any(not isinstance(entry, dict) for entry in state["history"])):
        raise ValueError("CI 状态损坏，保留原文件")
    return state


def load_state(base, issue_key, pr, repo=None):
    key = identity(base, issue_key, repo, pr)
    path = state_path(base, issue_key, pr, repo)
    if path.is_file():
        state = _read_state(path)
        if any(state.get(k) != v for k, v in key.items()):
            raise ValueError("CI 状态身份或版本不匹配")
        return state
    return dict(key, revision=0, history=[])


def save_state(base, issue_key, pr, state, repo=None):
    repo = repo or state.get("repository")
    with task_store.task_run_lock(base, issue_key):
        task_store.resolve_active_issue(base, issue_key)
        current = load_state(base, issue_key, pr, repo)
        if state["run_id"] != current["run_id"] or state["revision"] != current["revision"]:
            raise ValueError("CI run 或 revision 已变化，重新读取后操作")
        state["revision"] += 1
        task_store._write_json_atomic(state_path(base, issue_key, pr, repo), state)


def current_states(base, task):
    states = []
    withdrawn = task_store.withdrawn_repositories(task)
    for path in sorted(task_store.task_directory(base, task["issue_key"]).glob("ci-*.json")):
        st = _read_state(path)
        if st.get("run_id") != task["run_id"]:
            continue
        if st.get("repository") in withdrawn:
            # watch 可以观察同仓其它分支的 PR；它们的 CI 同样留作本 run 历史。
            identity_fields = ("schema_version", "issue_key", "run_id", "repository", "pr")
            key = {field: st.get(field) for field in identity_fields}
            if (key["issue_key"] != task["issue_key"] or not isinstance(key["pr"], str)
                    or not re.fullmatch(r"[1-9][0-9]*", key["pr"]) or path != path_for_identity(base, key)):
                raise ValueError("已撤回仓的 CI 历史路径与身份不一致")
            continue
        checked = load_state(base, task["issue_key"], st.get("pr"), st.get("repository"))
        if checked != st:
            raise ValueError("CI 状态路径与身份不一致")
        states.append(st)
    return states


def confirmation_state(state):
    """绑定当前检查事实，不让观察时间和历史追加改变质量确认。"""
    latest = state["history"][-1] if state.get("history") else {}
    result = {key: state.get(key) for key in ("repository", "pr", "run_id")}
    result.update({key: latest.get(key) for key in ("head", "verdict", "source")})
    for key in ("checks", "failing"):
        # 检查返回顺序不是事实变化；保留检查的身份、执行时间及全部结果字段。
        result[key] = sorted(latest.get(key) or [], key=lambda row: json.dumps(row, sort_keys=True))
    return result


def fetch_rollup(repo, pr):
    proc = subprocess.run(
        ["gh", "pr", "view", str(pr), "--repo", repo, "--json", "statusCheckRollup,headRefOid"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError("gh 调用失败：%s" % proc.stderr.strip())
    doc = json.loads(proc.stdout)
    if not isinstance(doc, dict):
        raise RuntimeError("CI 返回必须是 JSON 对象")
    checks = doc.get("statusCheckRollup")
    head = doc.get("headRefOid")
    if checks is not None and not isinstance(checks, list):
        raise RuntimeError("CI 返回的检查集合必须是列表")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head):
        raise RuntimeError("CI 返回的 PR Head 必须是完整提交 SHA")
    return checks if checks is not None else [], head


def cmd_watch(args):
    for name, minimum in (("interval", 1), ("start_timeout", 0), ("finish_timeout", 0)):
        value = getattr(args, name)
        if type(value) is not int or value < minimum:
            raise ValueError("CI %s 必须是大于等于 %d 的整数" % (name.replace("_", "-"), minimum))
    issue = task_store.resolve_active_issue(args.dir, args.issue_key)
    with task_store.task_run_lock(args.dir, issue):
        task_store.resolve_active_issue(args.dir, issue)
        task_store.check_expected_run(args.dir, issue, getattr(args, "expected_run_id", None))
        state = load_state(args.dir, issue, args.pr, getattr(args, "repo", None))
    started = time.monotonic()
    first_seen = None
    head = ""
    previous_signature = None
    while True:
        try:
            checks, observed_head = fetch_rollup(args.repo, args.pr)
            if head and head != observed_head:
                first_seen = None
            head = observed_head
        except (RuntimeError, json.JSONDecodeError, subprocess.TimeoutExpired) as err:
            print("观察失败：%s" % err, file=sys.stderr)
            return 4
        if not head:
            print("PR Head 未知，无法关联验证证据。", file=sys.stderr)
            return 4
        verdict, failing = classify(checks)
        elapsed = time.monotonic() - started
        signature = json.dumps([head, checks], sort_keys=True)
        if signature != previous_signature:
            print("[%ds] head=%s 检查=%d 判定=%s" % (elapsed, head[:8], len(checks), verdict))
            previous_signature = signature

        if verdict == "success":
            _log(state, args, "success", head, [], checks)
            save_state(args.dir, issue, args.pr, state)
            print("所有返回的检查明确成功；仍须核对目标用例是否实际执行及必需检查配置。")
            return 0
        if verdict in ("unknown", "skipped"):
            _log(state, args, verdict, head, [], checks)
            save_state(args.dir, issue, args.pr, state)
            print("检查含未知或跳过结果：先核对项目要求、触发条件和目标用例实际执行；复用覆盖当前 Head 与检查集合的有效决定，只有真实缺口需要补充决定。")
            return 3
        if verdict == "failure":
            _log(state, args, "failure", head, failing, checks)
            save_state(args.dir, issue, args.pr, state)
            print("失败检查：%s" % ", ".join(failing))
            print("先分析失败归因，再用 failures.py 核对人工决定及累计修复轮次。")
            return 2
        if verdict == "none":
            if elapsed > args.start_timeout:
                _log(state, args, "start_timeout", head, [], checks)
                save_state(args.dir, issue, args.pr, state)
                return pending_observation(state, "start_timeout", head, checks)
        else:  # pending
            if first_seen is None:
                first_seen = time.monotonic()
            if time.monotonic() - first_seen > args.finish_timeout:
                _log(state, args, "finish_timeout", head, [], checks)
                save_state(args.dir, issue, args.pr, state)
                return pending_observation(state, "finish_timeout", head, checks)
        time.sleep(args.interval)


def pending_observation(state, reason, head, checks):
    """预算只结束本次轮询，不制造人工决定或改变检查结果。"""
    print(json.dumps({"outcome": "pending", "reason": reason,
        "issue_key": state["issue_key"], "run_id": state["run_id"],
        "repository": state["repository"], "pr": state["pr"], "head": head,
        "checks": [{key: row[key] for key in ("name", "context", "status", "conclusion", "state", "detailsUrl", "targetUrl")
                    if key in row} if isinstance(row, dict) else {"state": "unknown", "reason": "检查条目不是对象"}
                   for row in checks],
        "resume": {"command": "ci.py watch", "issue_key": state["issue_key"],
                   "expected_run_id": state["run_id"], "repo": state["repository"], "pr": state["pr"]},
        "guidance": "保持待核验；沿当前 run/PR/Head 用平台等待或原 watch 继续观察，不因预算耗尽重跑 CI。无检查时核实触发条件；仅真实权限、缺口或风险决定交研发处理。Head 变化后按新候选核对报告。"}, ensure_ascii=False))
    return 5


def _log(state, args, verdict, head, failing, checks=None):
    state["history"].append(
        {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "verdict": verdict,
            "head": head,
            "failing": failing,
            "checks": checks or [],
            "source": "gh.statusCheckRollup",
        }
    )


def cmd_status(args):
    issue = task_store.resolve_issue(args.dir, args.issue_key)
    state = load_state(args.dir, issue, args.pr, getattr(args, "repo", None))
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("watch")
    p.add_argument("--expected-run-id", required=True)
    p.add_argument("--repo", required=True)
    p.add_argument("--pr", required=True)
    p.add_argument("--interval", type=int, default=POLL_INTERVAL, help="轮询间隔秒数，必须为正整数")
    p.add_argument("--start-timeout", type=int, default=START_TIMEOUT, help="检查启动预算秒数，非负整数")
    p.add_argument("--finish-timeout", type=int, default=FINISH_TIMEOUT, help="检查完成预算秒数，非负整数")
    p.add_argument("--dir", default=".")
    p.add_argument("--issue-key")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("status")
    p.add_argument("--repo")
    p.add_argument("--pr", required=True)
    p.add_argument("--dir", default=".")
    p.add_argument("--issue-key")
    p.set_defaults(func=cmd_status)

    args = parser.parse_args()
    try:
        task_store.station_project(args.dir)
        return args.func(args)
    except (ValueError, OSError) as error:
        print("错误：%s" % error, file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())

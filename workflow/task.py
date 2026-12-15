#!/usr/bin/env python3
"""单任务工位：takeover/archive/clean 及确定性任务检查点。"""
from __future__ import annotations

# 产品入口：先取得租约，再重新加载本版脚本；导入库模块不启动 CLI。
if __name__ == "__main__" and not globals().get("_AO_PRODUCT_ENTRY"):
    from pathlib import Path as _AoPath
    _ao_loader = _AoPath(__file__).resolve().parents[1] / "bootstrap/product_access.py"
    _ao_namespace = {"__file__": str(_ao_loader), "_AO_LOADER_SOURCE": _ao_loader.read_bytes()}
    exec(compile(_ao_namespace["_AO_LOADER_SOURCE"], str(_ao_loader), "exec"), _ao_namespace)
    raise SystemExit(_ao_namespace["python_entry"](__file__))


import argparse
import re
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from workflow import station_context
from workflow import authorization, issue_versions, jira_watermark, project_rules, quality, repair_strategy, repository_delivery, station_source, task_checks, task_store  # noqa: E402

STAGES = [
    "waiting_takeover",
    "task_intake",
    "design_review",
    "implementation",
    "pr_review",
    "ci_validation",
    "completed",
]

def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def admission(base):
    return project_rules.load_admission(station=base)


def profile(base):
    return project_rules.load_profile(station=base)


def resolve_issue(base, issue_key=None):
    return task_store.resolve_issue(base, issue_key)


def load(base, issue_key=None):
    return task_store.read_task(base, issue_key)


def save(base, task):
    task_store.write_task(base, task)


def require(base, issue_key=None):
    issue = task_store.resolve_issue(base, issue_key)
    task = load(base, issue)
    if task is None:
        print("错误：没有任务状态（先执行 task.py takeover）", file=sys.stderr)
        sys.exit(2)
    return task


def operation_summary(operation):
    """CLI 展示操作身份和进度；完整回执仍由原日志及 context --full 提供。"""
    if operation is None:
        return None
    result = {key: operation[key] for key in (
        "operation_id", "kind", "run_id", "expected_revision", "request_digest",
        "phase", "status", "archive_ref", "archive_result", "cleanup_result") if key in operation}
    steps = operation.get("steps", {})
    result["completed_steps"] = [name for name, step in steps.items() if step.get("receipt") is not None]
    result["pending_steps"] = [name for name, step in steps.items()
                               if step.get("receipt") is None and not step.get("superseded_by")]
    result["superseded_steps"] = [name for name, step in steps.items() if step.get("superseded_by")]
    result["pending_external_results"] = [row["operation_id"] for row in operation.get("retained_results", []) if row.get("result", {}).get("pending_external")]
    result["details"] = "repository context --full（读取完整操作与恢复回执）"
    if operation["kind"] == "takeover" and operation["status"] != "done":
        result["recovery"] = "输入不变沿原 takeover 恢复；版本误填且基线未冻结时使用 takeover-correct；退出先做 clean --check，不手改状态"
    return result


def takeover_overrides(values):
    overrides = {}
    for value in values:
        if "=" not in value:
            raise ValueError("显式分支格式为 repository=branch")
        name, branch = value.split("=", 1)
        if name in overrides:
            raise ValueError("重复显式分支")
        overrides[name] = branch
    return overrides


def cmd_takeover(args):
    from workflow import station, jira_watermark
    overrides = takeover_overrides(args.explicit_branch)
    request = {"issue_key": args.issue_key, "task_class": args.task_class, "version": args.version,
               "profile": args.profile, "optional_repositories": args.optional_repository,
               "explicit_branches": overrides}
    if getattr(args, "jira_input", None):
        request["jira_snapshot"] = json.loads(Path(args.jira_input).read_text(encoding="utf-8"))
    if args.continuation_input:
        request["continuations"] = json.loads(Path(args.continuation_input).read_text(encoding="utf-8"))
    try:
        result = station.takeover(args.dir, request, args.operation_id, args.expected_revision)
    except jira_watermark.FieldReadError as error:
        print(json.dumps(error.diagnostic(args.issue_key), ensure_ascii=False, indent=2))
        return 2
    from workflow import external_sync
    current = task_store.read_task(args.dir)
    print(json.dumps(dict(operation_summary(result), **external_sync.safe_actions(args.dir, current)), ensure_ascii=False, indent=2))
    return 0


def cmd_takeover_correct(args):
    from workflow import station, station_takeover, external_sync
    operation = station_takeover.correct(args.dir, args.issue_key, args.expected_run_id,
        args.operation_id, args.expected_revision, args.expected_request_digest,
        args.version, takeover_overrides(args.explicit_branch), args.decision_ref)
    result = station.takeover(args.dir, operation["request"], operation["operation_id"], operation["expected_revision"])
    current = task_store.read_task(args.dir)
    print(json.dumps(dict(operation_summary(result), **external_sync.safe_actions(args.dir, current)), ensure_ascii=False, indent=2))
    return 0


def cmd_handoff_continuations(args):
    from workflow import task_handoff, engineering_baseline
    packet = json.loads(Path(args.input).read_text(encoding='utf-8'))
    if engineering_baseline.digest(packet) != args.expected_digest:
        raise ValueError('接续正文摘要不匹配，先核对 Jira 最新有效接续点')
    print(json.dumps(task_handoff.continuation_input(packet), ensure_ascii=False, indent=2))
    return 0


def cmd_handoff_restore(args):
    from workflow import task_handoff
    packet = station_context.read_object(args.input, '接续正文')
    evidence = json.loads(Path(args.evidence).read_text()) if args.evidence else []
    result = task_handoff.restore(args.dir, packet, args.expected_digest, args.expected_run_id,
        args.expected_revision, args.source_ref, args.decision_ref, evidence)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_lifecycle(args):
    from workflow import station
    request = json.loads(Path(args.input).read_text(encoding="utf-8"))
    if args.cmd == 'archive' and 'handoff' not in request:
        raise ValueError('任务归档 input 需包含 handoff（plan/progress/remaining/environment）；先整理持久接续材料')
    readback = json.loads(Path(args.jira_readback).read_text()) if args.jira_readback else None
    result = station.execute(args.dir, args.cmd, args.issue_key, args.expected_run_id,
                             args.expected_revision, args.operation_id, request, jira_readback=readback)
    print(json.dumps({key: result.get(key) for key in ("operation_id", "kind", "run_id", "status", "cleanup_result", "archive_result")}, ensure_ascii=False))
    return 0 if result['status'] == 'done' else 2


def cmd_cleanup_readback(args):
    from workflow import station_cleanup
    receipt = station_context.read_object(args.input, '清理成果更正回读')
    print(json.dumps(station_cleanup.correction_readback(args.dir, args.operation_id, receipt), ensure_ascii=False, indent=2))
    return 0


def cmd_cleanup_plan(args):
    from workflow import station_cleanup
    with task_store.task_state_lock(args.dir, execution=False):
        task_store.check_expected_run(args.dir, args.issue_key, args.expected_run_id)
        print(json.dumps(station_cleanup.plan(args.dir, getattr(args, 'scope', 'task')), ensure_ascii=False, indent=2))
    return 0


def cmd_cleanup_preflight(args):
    from workflow import station_resources
    with task_store.task_state_lock(args.dir, execution=False):
        task = task_store.check_expected_run(args.dir, args.issue_key, args.expected_run_id)
        from workflow import station_clean, station_clean_view, station_operation
        station_clean_view.emit(station_clean.check(args.dir, task,
                                                   request={'scope': getattr(args, 'scope', 'task')}),
                                details=getattr(args, 'details', False))
    return 0


def cmd_source_readiness(args):
    with task_store.task_state_lock(args.dir):
        task = task_store.check_expected_run(args.dir, args.issue_key, args.expected_run_id)
        task_store.require_development(args.dir, task)
        if task["stage"] not in ("task_intake", "design_review"):
            raise ValueError("仓库就绪检查只在开始编码前执行")
        if args.confirm_digest:
            path = task_store.task_directory(args.dir, task["issue_key"]) / "source-readiness.json"
            if path.is_symlink():
                raise ValueError("就绪证据不能是符号链接")
            record = json.loads(path.read_text())
            snapshot = station_source.readiness_snapshot(args.dir, task)
            if record.get("status") != "observed" or record.get("snapshot") != snapshot or args.confirm_digest != snapshot["digest"] or not args.decision_ref:
                raise ValueError("就绪确认缺失或仓库事实变化")
            record.update(accepted_digest=args.confirm_digest, decision_ref=args.decision_ref)
            task_store._write_json_atomic(path, record)
        else:
            record = station_source.prepare_readiness(args.dir, task)
        print(json.dumps(record, ensure_ascii=False, indent=2))
    return 0


def cmd_repository_add(args):
    from workflow import station
    issue = task_store.resolve_issue(args.dir, args.issue_key)
    pull_request = project_rules.read_json_object(Path(args.existing_pr_input)) if args.existing_pr_input else None
    result = station.scope_change(args.dir, issue, args.expected_run_id,
        args.expected_revision, args.operation_id, args.repo, args.work_branch,
        args.base_branch, [args.scope], args.verification, args.expected_head, pull_request=pull_request)
    print(json.dumps(operation_summary(result), ensure_ascii=False, indent=2))
    return 0


def cmd_repository_amend(args):
    from workflow import station
    issue = task_store.resolve_issue(args.dir, args.issue_key)
    result = station.amend_scope(args.dir, issue, args.expected_run_id,
        args.expected_revision, args.operation_id, args.repo, args.expected_binding_digest,
        args.expected_head, [args.scope], args.verification, args.decision_ref)
    print(json.dumps(operation_summary(result), ensure_ascii=False, indent=2))
    return 0


def cmd_repository_list(args):
    print(json.dumps(load(args.dir, args.issue_key)["task_repositories"], ensure_ascii=False, indent=2))
    return 0


def repository_context(base, task):
    from workflow import archive_store, station_operation, station_layout
    return {"issue_key": task["issue_key"], "run_id": task["run_id"], "revision": task["_revision"],
            "operation": station_operation.read(base),
            "station": str(Path(base).resolve()), "engineering_baseline": task["engineering_baseline"],
            "task_repositories": task["task_repositories"],
            "repositories": task.get("repositories", []),
            "paths": {"source": str(Path(base).resolve() / station_layout.station_name(base, "repositories")),
                      "config": str(Path(base).resolve() / station_layout.station_name(base, "configuration")),
                      "runtime": str(Path(base).resolve() / station_layout.station_name(base, "task-runtime")),
                      "archive": str(archive_store.root(base))}}


def cmd_repository_context(args):
    result = repository_context(args.dir, load(args.dir, args.issue_key))
    if not args.full:
        result["operation"] = operation_summary(result["operation"])
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


@task_store.task_mutation
def cmd_snapshot(args):
    task = require(args.dir, args.issue_key)
    if task["facts"].get("jira_snapshot"):
        print("当前 run 已保存 Jira 初始快照，保留原记录。")
        return 0
    try:
        payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError("无法读取初始快照：%s" % error) from error
    if not isinstance(payload, dict):
        raise ValueError("初始快照必须是对象")
    issue = payload.get("issue", {})
    if (not isinstance(issue, dict) or issue.get("key") != task["issue_key"]
            or not isinstance(issue.get("fields"), dict)
            or not isinstance(payload.get("source_ref"), str) or not payload["source_ref"].strip()):
        raise ValueError("初始快照必须包含当前 issue.key、fields 和 source_ref")
    if project_rules.scan_sensitive(admission(args.dir), json.dumps(payload, ensure_ascii=False)):
        raise ValueError("初始快照含敏感内容，请先脱敏")
    task["facts"]["jira_snapshot"] = payload
    task["history"].append({"ts": now(), "event": "jira_snapshot", "source_ref": payload["source_ref"]})
    save(args.dir, task)
    print("已保存当前 run 的 Jira 初始快照。")
    return 0


@task_store.task_mutation
def cmd_record(args):
    if args.key == "station_contract":
        raise ValueError("station_contract 由接管入口管理，不能通过 record 修改")
    if args.key in ("handoff_resume", "required_repair_handoff"):
        raise ValueError("handoff_resume 由归档恢复入口管理，不能通过 record 修改")
    task = require(args.dir, args.issue_key)
    if args.key == repair_strategy.OVERRIDE_FACT:
        raise ValueError("修复策略只允许通过 repair-strategy set/clear 修改")
    if args.key in (issue_versions.FACT, "jira_snapshot", "agenticops_version") or (args.key == "problem_version" and issue_versions.rules(args.dir, task)):
        raise ValueError("初始快照和版本规划不允许 record 或 --force 覆盖；用 issue-versions 提交有效版本及用户确认来源")
    spec = admission(args.dir)
    valid = project_rules.known_fact_keys(spec, task["task_class"])
    if args.key not in valid and not args.force:
        print(
            "错误：%s 不是 %s 的已知 fact key。可用：%s\n"
            "（确需自定义键加 --force；改规则请改当前 Project admission.json）"
            % (args.key, task["task_class"], "、".join(valid)),
            file=sys.stderr,
        )
        return 2
    value = args.value
    if getattr(args, "input", None):
        rules = quality.config(args.dir, task)
        plan_keys = rules.get("plan_fact_keys", []) if quality.enabled(task, rules) else []
        if args.key != "fix_plan" and args.key not in plan_keys:
            raise ValueError("--input 仅用于以 JSON 对象记录项目声明的方案事实")
        try:
            value = json.loads(Path(args.input).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError("无法读取方案 JSON：%s" % error) from error
        if not isinstance(value, dict):
            raise ValueError("方案 JSON 必须是对象")
    if not (isinstance(value, dict) or str(value).strip()):
        print("错误：%s 的值为空，空值等于没记录" % args.key, file=sys.stderr)
        return 2
    task["facts"][args.key] = value
    task["history"].append({"ts": now(), "event": "record", "key": args.key, "value": value})
    save(args.dir, task)
    print("已记录：%s = %s" % (args.key, json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else value))
    return 0


def _strategy_payload(base, task):
    return repair_strategy.resolve(base, task)


def cmd_repair_strategy_list(args):
    try:
        catalog = repair_strategy.list_strategies(args.dir)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        print("修复策略配置不可用；原任务流程不受影响：%s" % error, file=sys.stderr)
        return 2
    print("缺陷修复策略：")
    for item in catalog["strategies"]:
        suffix = "（公司默认）" if item["id"] == catalog["default"] else ""
        print("  - %s %s%s：%s" % (item["id"], item["label"], suffix, item["description"]))
        for guidance in item["guidance"]:
            print("      · %s" % guidance)
    return 0


def cmd_repair_strategy_show(args):
    task = require(args.dir, args.issue_key)
    value = _strategy_payload(args.dir, task)
    print(json.dumps(value, ensure_ascii=False, indent=2) if args.json else _strategy_summary(value))
    return 0


def _strategy_summary(value):
    if not value.get("applicable"):
        return "修复策略：不适用"
    if not value.get("available"):
        return "修复策略：暂不可用（%s）" % "；".join(value.get("warnings", []))
    effective = value["effective"]
    suffix = "，可在 Q2 前调整" if effective["source"] != "user_override" else ""
    source = {"company_default": "公司默认", "project_default": "项目默认",
              "user_override": "当前任务设置"}.get(effective["source"], effective["source"])
    text = "修复策略：%s（%s%s）" % (effective["label"], source, suffix)
    if value.get("warnings"):
        text += "\n策略提示：" + "；".join(value["warnings"])
    return text


@task_store.task_mutation
def cmd_repair_strategy_set(args):
    task = require(args.dir, args.issue_key)
    if task.get("task_class") != repair_strategy.TASK_CLASS:
        print("当前任务类型为 %s，缺陷修复策略不适用；任务状态未改变。" % task.get("task_class"))
        return 0
    mutable, reason = repair_strategy.can_change(args.dir, task)
    if not mutable:
        print("错误：%s" % reason, file=sys.stderr)
        return 2
    try:
        catalog = repair_strategy.list_strategies(args.dir)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        print("错误：修复策略配置不可用，任务状态未改变：%s" % error, file=sys.stderr)
        return 2
    known = {item["id"] for item in catalog["strategies"]}
    if args.id not in known:
        print("错误：未知修复策略 %s；可选：%s。任务状态未改变。" % (args.id, "、".join(sorted(known))), file=sys.stderr)
        return 2
    value = {"id": args.id, "source": "user", "note": args.note or ""}
    task["facts"][repair_strategy.OVERRIDE_FACT] = value
    task["history"].append({"ts": now(), "event": "repair_strategy_set", "value": value})
    save(args.dir, task)
    print("已设置当前 run 的缺陷修复策略：%s" % args.id)
    return 0


@task_store.task_mutation
def cmd_repair_strategy_clear(args):
    task = require(args.dir, args.issue_key)
    if task.get("task_class") != repair_strategy.TASK_CLASS:
        print("当前任务类型为 %s，缺陷修复策略不适用；任务状态未改变。" % task.get("task_class"))
        return 0
    mutable, reason = repair_strategy.can_change(args.dir, task)
    if not mutable:
        print("错误：%s" % reason, file=sys.stderr)
        return 2
    if repair_strategy.OVERRIDE_FACT not in task["facts"]:
        print("当前 run 没有任务级修复策略覆盖，状态未改变。")
        return 0
    del task["facts"][repair_strategy.OVERRIDE_FACT]
    task["history"].append({"ts": now(), "event": "repair_strategy_clear"})
    save(args.dir, task)
    print("已清除当前 run 的修复策略覆盖。")
    return 0


def cmd_issue_versions(args):
    with task_store.task_run_lock(args.dir, args.issue_key):
        task = require(args.dir, args.issue_key)
        task_store.require_development(args.dir, task)
        if task["run_id"] != args.expected_run_id:
            raise ValueError("任务 run 已变化，拒绝旧的影响版本规划")
        prepared = any(r.get("base_sha") for r in task.get("repositories", []))
        if task["stage"] not in ("waiting_takeover", "task_intake", "design_review"):
            raise ValueError("已固化版本规划或已进入实现；先归档并受控 clean，再按新修复线 takeover")
        try:
            payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError("无法读取影响版本输入文件：%s" % error) from error
        plan = issue_versions.resolve(args.dir, task, payload)
        if prepared:
            candidate = dict(task, facts=dict(task["facts"], **{issue_versions.FACT: plan}))
            problems = issue_versions.problems(args.dir, candidate)
            # resolve 已核验当前目标分支证据；冻结基线独立按受控工作树验证，
            # 不要求历史开发起点等于当前远端 Head，也不改写该起点。
            try:
                station_source.inspect(args.dir, task["engineering_baseline"])
            except ValueError as error:
                problems.append("已准备开发基线无效：%s" % error)
            if problems:
                raise ValueError("；".join(problems) + "；先归档并 clean，再 takeover 准备正确基线")
        if project_rules.scan_sensitive(admission(args.dir), json.dumps(plan, ensure_ascii=False)):
            raise ValueError("影响版本输入含敏感内容，脱敏后再提交")
        task["facts"][issue_versions.FACT] = plan
        task["facts"].setdefault("jira_snapshot", plan["observed"])
        task["facts"]["problem_version"] = "、".join(v["name"] for v in plan["versions"])
        task["history"].append({"ts": now(), "event": "issue_versions", "primary_branch": plan["primary_branch"]})
        authorization.revoke_authorization(args.dir, task["issue_key"], "issue_versions_changed")
        save(args.dir, task)
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    return 0


@task_store.task_mutation
def cmd_repository_record(args):
    task = require(args.dir, args.issue_key)
    item = next(
        (repo for repo in task.get("repositories", []) if repo.get("repository") == args.repo),
        None,
    )
    if item is None:
        print("错误：仓库不在当前任务中：%s" % args.repo, file=sys.stderr)
        return 2
    if args.pr is None and args.ci is None and not getattr(args, "delivery_input", None):
        print("错误：至少提供 --pr 或 --ci", file=sys.stderr)
        return 2
    binding = task["task_repositories"][args.repo]
    repair_digest = args.repair_delivery_digest
    if bool(repair_digest) != bool(args.decision_ref) or (repair_digest and not args.delivery_input):
        raise ValueError("交付修补需要原记录摘要、合并回读和研发决定")
    before = (item["pull_request"], item["ci"], list(binding["deliveries"]))
    if args.pr is not None:
        if not re.fullmatch(r"[1-9][0-9]*", str(args.pr)):
            raise ValueError("--pr 必须为正整数编号（例如 3615），不能使用 PR URL；请取 URL 末尾编号重新登记")
        item["pull_request"] = args.pr
    if args.ci is not None:
        item["ci"] = args.ci
    event = {"ts": now(), "event": "repository_result", "repository": args.repo}
    if args.delivery_input:
        delivery = json.loads(Path(args.delivery_input).read_text(encoding="utf-8"))
        evidence = {"delivery": delivery, "decision_ref": args.decision_ref}
        if project_rules.scan_sensitive(admission(args.dir), json.dumps(evidence, ensure_ascii=False)):
            raise ValueError("交付回读或决定包含敏感内容")
        repaired = repository_delivery.record(binding, delivery, repair_digest)
        if repaired is not None:
            event.update(repaired_delivery=repaired, decision_ref=args.decision_ref)
    if before == (item["pull_request"], item["ci"], binding["deliveries"]):
        print("仓库结果已记录：" + args.repo)
        return 0
    task["history"].append(event)
    save(args.dir, task)
    print("已记录仓库结果：%s" % args.repo)
    return 0


def _check_advance(task, target, base, spec):
    if target == "completed":
        from workflow import repair_delivery, station
        result = station.evaluate_completion(base, task)
        if result["problems"] or not repair_delivery.enabled(task):
            return result["problems"]
        return repair_delivery.close_problems(base, task, result["proof"])
    return task_checks.check_advance(task, target, base, spec)


def cmd_advance(args):
    issue = task_store.resolve_issue(args.dir, args.issue_key)
    with task_store.task_run_lock(args.dir, issue, refresh_activity=False, ownership=False):
        task = task_store.check_expected_run(args.dir, issue, args.expected_run_id)
        if (task.get("stage") == "completed" and task.get("terminal_proof")
                and args.expected_stage in ("ci_validation", "completed")):
            # 已完成提交点仅补收敛原授权撤销；不以历史归属恢复开发或重跑验收。
            from workflow import sync_recovery
            sync_recovery.require_receipt(args.dir, task)
        else:
            from workflow import jira_ownership
            jira_ownership.require(args.dir, issue)
            task_store.require_development(args.dir, task)
        result = _cmd_advance_locked(args)
        if result == 0:
            from workflow import execution
            execution.touch(args.dir, execution.session_id())
        return result


def _cmd_advance_locked(args):
    task = load(args.dir, args.issue_key)
    # completed 是已核验的提交点；中断重试只收敛派生状态，不重复推进或重做验收。
    if task["stage"] == "completed" and args.expected_stage in ("ci_validation", "completed"):
        _finish_completion(args.dir, task)
        print("任务已完成，授权撤销已收敛；需要退出时先核实保全，再清理任务。")
        _print_next(task, args.dir)
        return 0
    task_store.resolve_active_issue(args.dir, args.issue_key)
    if task.get("stage") != getattr(args, "expected_stage", None):
        raise ValueError("任务阶段已变化或缺少 --expected-stage（当前 %s）；拒绝重复推进" % task.get("stage"))
    idx = STAGES.index(task["stage"])
    if idx + 1 >= len(STAGES):
        print("任务已在最终阶段 completed")
        return 0
    target = STAGES[idx + 1]
    problems = _check_advance(task, target, args.dir, admission(args.dir))
    if problems:
        for p in problems:
            print("阻止推进：%s" % p, file=sys.stderr)
        return 3
    from workflow import jira_worklog
    worklog_warning = jira_worklog.settle_boundary(args.dir, task)
    if worklog_warning:
        print(worklog_warning, file=sys.stderr)
    if target == "completed":
        from workflow import station
        station.apply_completion(task, station.completion_proof(args.dir, task))
    task["stage"] = target
    task["pending"] = None
    task["history"].append({"ts": now(), "event": "advance", "stage": target, "note": args.note})
    save(args.dir, task)
    if target == "completed":
        _finish_completion(args.dir, task)
    print("已推进到阶段：%s（依据：%s）" % (target, args.note))
    _print_next(task, args.dir)
    return 0


def _finish_completion(base, task):
    authorization.revoke_authorization(base, task["issue_key"], "task_completed")
    if task_store.task_status(base, task["issue_key"]) != "completed":
        task_store.set_status(base, task["issue_key"], "completed")


@task_store.task_mutation
def cmd_block(args):
    task = require(args.dir, args.issue_key)
    task["pending"] = {"ts": now(), "stage": task["stage"], "reason": args.reason}
    task["history"].append({"ts": now(), "event": "block", "reason": args.reason})
    save(args.dir, task)
    print("已记录 pending 门禁并停止：%s" % args.reason)
    print("恢复时先执行 task.py status --issue-key %s 查看 pending 正文。" % task["issue_key"])
    return 0


def cmd_interaction_path(args):
    from workflow import station_takeover
    # 首次接管和原 run 恢复都需要先保存标记回读；材料入口不授予开发权限。
    with task_store.task_state_lock(args.dir, ownership=False):
        issue = task_store.resolve_issue(args.dir, args.issue_key)
        task = task_store.check_expected_run(args.dir, issue, args.expected_run_id)
        if getattr(args, 'purpose', 'development') == 'takeover':
            if task.get('archive_ref') or task.get('outcome') in ('completed', 'interrupted'):
                raise ValueError('当前 run 已结束或归档，不能准备接管恢复输入')
            station_takeover.require_external(args.dir, task)
            path = task_store.interaction_path(args.dir, issue, task['run_id'], args.name, create=True)
            print(path)
            return 0
        if not station_takeover.preparing(args.dir, task):
            from workflow import jira_ownership
            jira_ownership.require(args.dir, issue)
            return _cmd_development_interaction(args)
        path = task_store.interaction_path(args.dir, issue, task['run_id'], args.name, create=True)
        print(path)
        return 0


@task_store.task_mutation
def _cmd_development_interaction(args):
    task = load(args.dir, args.issue_key)
    if task is None:
        raise ValueError("任务状态缺失：%s" % args.issue_key)
    path = task_store.interaction_path(
        args.dir, task["issue_key"], task["run_id"], args.name, create=True
    )
    print(path)
    return 0


def cmd_runtime_path(args):
    from workflow import station_directories
    with task_store.task_state_lock(args.dir, execution=False):
        task = task_store.check_expected_run(args.dir, args.issue_key, args.expected_run_id)
        if task.get("archive_ref") or task.get("outcome") != "in_progress":
            raise ValueError("任务已归档或非进行中，不能继续取得 runtime 路径")
        path = station_directories.runtime_child(args.dir, task, args.name)
        station = Path(args.dir).resolve()
        station_id = station_context.read_binding(args.dir)["station_id"]
        print(json.dumps({"station": str(station), "station_id": station_id,
                          "run_id": task["run_id"], "local_repository": str(path)},
                         ensure_ascii=False, indent=2))
    return 0


NEXT_GUIDE = {
    "waiting_takeover": "按 takeover.next_step 完成标记和摘要回读；缺项显示接管待收尾，独立分析可继续进入 task_intake",
    "task_intake": "checklist/record 完成准入 -> repository add 登记修改范围及工作分支（完整工程源码已在 takeover 准备，不代表应用已运行）-> 源码分析 -> advance；Jira 状态同步失败记录警告并继续",
    "design_review": "基于 source 完整工程形成方案 -> 新任务 source-readiness 核验仓库及目标分支 -> 研发工程师确认 -> workflow/authorization.py grant -> advance；Jira 尽力回写，失败不阻断",
    "implementation": "在授权范围内实现和验证，按项目规则核对实际证据；继续已授权的提交、推送和 Draft PR，汇总外部同步警告",
    "pr_review": "按项目规则完成用例验收与代码审查，核对 next 返回的阻塞项后 advance",
    "ci_validation": "回读当前 PR Head 的 CI、审查和验收事实；按完成预检接续合并回读、Jira 同步与本地收尾",
    "completed": "核实持久成果并预检任务清理；原方案已明确覆盖且范围一致时复用决定，未知数据或范围扩大再确认",
}


def _next_guidance(base, task):
    """项目提示只影响展示，配置异常不能改变门禁或已完成的状态写入。"""
    fallback = NEXT_GUIDE.get(task["stage"], "")
    try:
        overrides = project_rules.class_spec(admission(base), task["task_class"]).get("stage_guidance", {})
        if (not isinstance(overrides, dict) or any(key not in NEXT_GUIDE or not isinstance(value, str)
                or not value.strip() for key, value in overrides.items())):
            raise ValueError("stage_guidance 必须映射已知阶段到非空提示")
        return overrides.get(task["stage"], fallback), []
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return fallback, ["项目阶段指引不可用，已使用通用指引：%s" % error]


def _print_next(task, base):
    from workflow import external_sync
    sync = external_sync.safe_actions(base, task)
    for item in progress_view(base, task, sync)["summary"]:
        print(item)
    print(json.dumps(sync, ensure_ascii=False, indent=2))
    if task.get("archive_ref"):
        print("已有归档记录；核实新增成果，回读 cleanup-plan 并确认后清理任务。")
        return
    if not task.get("run_id"):
        print("旧状态缺少 run_id：可查看历史，不得直接发起流程写入；需人工确认恢复方案。")
        return
    print("请求绑定：--expected-run-id %s --expected-stage %s（expected-stage 仅用于 advance）"
          % (task["run_id"], task["stage"]))
    guidance, warnings = _next_guidance(base, task)
    print("下一步：%s" % guidance)
    for warning in warnings:
        print("提示：" + warning)
    print("项目启用 recorded_decision 时，使用 quality.py status/apply 核对用例和用户处置；文本 verification 不代表通过。")


def delivery_handoff(task, blockers):
    """根据现有完成预检给接续动作；不推断远端事实或签发清理授权。"""
    if task["stage"] == "completed":
        return {"action": "cleanup_preflight", "guidance": "本地已完成；核实持久成果并执行 task 范围清理预检。原方案已明确授权且实际范围一致时复用决定；保留 config 和可复用源码，未知数据或范围扩大先集中确认。"}
    if task["stage"] != "ci_validation":
        return None
    if any("awaiting_merge" in str(problem) for problem in blockers):
        return {"action": "verify_merge", "guidance": "先主动回读全部目标 PR，核对当前 Head 和目标分支。已 Ready 且待合并时明确由审查人处理；会话仍在运行时继续观察。接续时直接回读；确认合并后记录 delivery，继续 Jira 与本地收尾。"}
    if blockers:
        return {"action": "resolve_delivery_blockers", "guidance": "按全部完成缺项复用或补齐当前候选证据；Agent 可处理的继续执行，只集中交接缺失的真实事实、权限或人工决定。"}
    return {"action": "sync_jira_then_complete", "guidance": "完成预检通过；先按实时 Jira 状态顺序补齐字段和已配置转换并回读，处理同步待办，再 advance completed 并执行 task 清理预检。未知写入先恢复原操作；本地完成与 Jira 结果分别报告。"}


def progress_view(base, task, sync):
    """投影本地可核验事实；实时 GitHub 和 Jira 回读仍由 Agent 完成。"""
    from workflow import engineering_baseline, external_sync, jira_status, pr_ready

    summary = []
    locally_complete = task["stage"] == "completed"
    if locally_complete:
        summary.append("本轮执行已完成；仍须凭任务清理回执确认工位释放。")
    elif task.get("archive_ref"):
        summary.append("当前 run 已归档；整单仍须核对后续工作和工位释放。")
    else:
        summary.append("任务仍在进行；Agent 继续当前阶段已授权工作。")
    if not task.get("archive_ref"):
        for repo in task.get("repositories", []):
            name = repo["repository"]
            binding = task.get("task_repositories", {}).get(name)
            pr = repo.get("pull_request")
            try:
                receipt = (repository_delivery.current(binding, pr_ready.local_head(repo))
                           if pr and binding and binding.get("deliveries") else None)
            except (KeyError, TypeError, subprocess.TimeoutExpired):
                receipt = None
            if receipt:
                summary.append(f"{name} PR #{receipt['pr']} 已回读合入 {receipt['target_branch']}。")
            elif pr:
                summary.append(f"{name} PR #{pr} 尚无当前候选的合并回执；由 Agent 回读 GitHub 核对。")
    try:
        plan = task.get("facts", {}).get(issue_versions.FACT, {})
        receipts = external_sync.load(base, task)
        if plan.get("sequential_delivery"):
            line = receipts.get("repair_line", {})
            plan_digest = engineering_baseline.digest(plan)
            current = receipts.get("repair_impact", {}).get("plan_digest") == plan_digest
            summary.append("当前修复线 %s；影响版本%s。" % (plan["primary_branch"],
                "已有本轮 Jira 回执" if current else "待 Agent 核对并回读 Jira"))
            if line.get("plan_digest") != plan_digest:
                summary.append("本轮修复线交付及后续修复线尚待核对。")
            else:
                if line.get("fix_version_ids"):
                    summary.append("已留存本轮修复版本的 Jira 回执；收尾时复核当前交付。")
                if line.get("next_branch"):
                    summary.append("交付回执曾记录下一条修复线 %s；按完成预检确认能否接续。" % line["next_branch"])
        attempts = jira_status.observed_attempts(base, task)
        merged = attempts.get("merged", {})
        observed = merged.get("readback_status")
        if merged.get("outcome") == "satisfied" and merged.get("reason") == "target_already_reached":
            observed = observed or merged.get("from_status")
        if merged.get("outcome") in ("satisfied", "succeeded") and observed:
            summary.append("Jira 结算已回读为 %s；当前状态由 Agent 重新核对。" % observed)
        elif "merged" in jira_status.config(base, task).get("attempts", {}):
            summary.append("Jira 结算尚无本轮完成回执；由 Agent 核对状态和同步待办。")
    except (OSError, ValueError, KeyError, TypeError):
        summary.append("版本或 Jira 记录未能核验；由 Agent 重新核对。")
    if sync.get("sync_diagnostics"):
        summary.append("Jira 同步待办未能完整读取。")
    elif sync.get("sync_actions"):
        summary.append("仍有 Jira 协作事项待核对，详见同步待办。")
    return {"summary": summary}


def cmd_next(args):
    """只给确定性门禁和具体接力，不代替 Agent 或自动制造授权。"""
    import contextlib
    import io
    from workflow import external_sync, repair_delivery
    task = require(args.dir, args.issue_key)
    if task.get("archive_ref"):
        sync = external_sync.safe_actions(args.dir, task)
        print(json.dumps({"issue_key": task["issue_key"], "run_id": task["run_id"],
            "advance_ready": False, "next_stage": None, "archive_ref": task["archive_ref"],
            "guidance": "核实持久归档与新增成果；回读 cleanup-plan，确认后执行 clean",
            "progress": progress_view(args.dir, task, sync), **sync}, ensure_ascii=False, indent=2))
        return 0
    index = STAGES.index(task["stage"])
    target = STAGES[index + 1] if index + 1 < len(STAGES) else None
    diagnostic = io.StringIO()
    with contextlib.redirect_stdout(diagnostic):
        blockers = _check_advance(task, target, args.dir, admission(args.dir)) if target else []
        if target:
            try:
                task_store.require_development(args.dir, task)
            except ValueError as error:
                blockers.append(str(error))
    rules = quality.config(args.dir, task)
    current = quality.report(quality.load(args.dir, task), rules, quality.context(args.dir, task), base=args.dir, task=task) if quality.enabled(task, rules) else {}
    points = rules.get("stage_checkpoints", {}).get(target, []) if current else []
    guidance, guidance_warnings = _next_guidance(args.dir, task)
    sync = external_sync.safe_actions(args.dir, task, current)
    payload = {"issue_key": task["issue_key"], "run_id": task["run_id"], "stage": task["stage"],
                      "next_stage": target, "advance_ready": bool(target and not blockers),
                      "blockers": blockers, "diagnostics": diagnostic.getvalue().splitlines(),
                      "pending": task.get("pending"), "guidance": guidance,
                      "guidance_warnings": guidance_warnings,
                      "checkpoints": {p: current["checkpoints"][p] for p in points},
                      "publications": current.get("publications", {}),
                      "progress": progress_view(args.dir, task, sync), **sync,
                      "continuity": "在现有授权内连续完成可执行步骤；只为缺少事实、必要人工决定、权限不足或外部写结果不明暂停。"}
    withdrawn = task_store.withdrawn_repositories(task)
    if withdrawn:
        payload["withdrawn_repositories"] = {name: row["decision_ref"] for name, row in withdrawn.items()}
    strategy = _strategy_payload(args.dir, task)
    handoff = delivery_handoff(task, blockers)
    if repair_delivery.enabled(task):
        payload["draft_pr_blockers"] = repair_delivery.impact_problems(args.dir, task)
        line = external_sync.load(args.dir, task).get("repair_line")
        if line and line["next_branch"] and blockers == [repair_delivery.next_line_guidance(line["next_branch"])]:
            handoff = {"action": "continue_repair_line", "next_branch": line["next_branch"],
                       "guidance": blockers[0]}
    if handoff:
        payload["delivery_handoff"] = handoff
        payload["guidance"] = handoff["guidance"]
    if task.get("task_class") == repair_strategy.TASK_CLASS:
        payload["repair_strategy"] = strategy
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_checklist(args):
    task = load(args.dir, args.issue_key) if args.issue_key or not args.task_class else None
    task_class = args.task_class or (task or {}).get("task_class")
    spec = admission(args.dir)
    task_classes = tuple(sorted(spec["task_classes"]))
    if not task_class:
        print("错误：请用 --issue-key 或 --task-class 指定（%s）" % "/".join(task_classes), file=sys.stderr)
        return 2
    try:
        cls = project_rules.class_spec(spec, task_class)
    except ValueError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 2
    facts = (task or {}).get("facts", {})
    if args.json:
        payload = {
            "task_class": task_class,
            "required_facts": cls.get("required_facts", []),
            "optional_facts": cls.get("optional_facts", []),
            "recorded": facts,
            "missing": [f["key"] for f in project_rules.missing_required(spec, task_class, facts)],
            "verification_rules": spec.get("verification_rules", {}),
            "quality_mode": cls.get("quality_mode", "text_required"),
        }
        if task_class == repair_strategy.TASK_CLASS and task:
            payload["repair_strategy"] = _strategy_payload(args.dir, task)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print("准入清单：%s（%s）" % (cls["title"], task_class))
    if task_class == repair_strategy.TASK_CLASS and task:
        print(_strategy_summary(_strategy_payload(args.dir, task)))
    flexible = cls.get("quality_mode") == "recorded_decision"
    print("核对项（缺项须披露并在质量检查点处置）：" if flexible else "必填项（缺一不可，advance 硬拦）：")
    for f in cls.get("required_facts", []):
        got = facts.get(f["key"])
        mark = "✓" if got else "✗"
        print("  %s %s（--key %s）来源：%s" % (mark, f["label"], f["key"], f.get("source", "")))
        if got:
            print("      已记录：%s" % got)
        else:
            print("      补卡建议：%s" % f["supplement"])
    optional = cls.get("optional_facts", [])
    if optional:
        print("可选项（有则记录）：")
        for f in optional:
            print("  - %s（--key %s）%s" % (f["label"], f["key"], f.get("note", "")))
    missing = project_rules.missing_required(spec, task_class, facts)
    print("结论：%s" % (("缺 %d 项，须披露并处置" if flexible else "缺 %d 项，不得离开 task_intake") % len(missing) if missing else "必填项齐备"))
    return 0


def cmd_branch(args):
    try:
        info = project_rules.resolve_branches(profile(args.dir), args.repo)
    except (LookupError, ValueError) as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 2
    print("仓库：%s" % info["repository"])
    print("基线分支（baseline）：%s" % (info["baseline_branch"] or "未登记"))
    print("开发分支（dev）：%s" % (info["dev_branch"] or "未登记"))
    return 0


def cmd_status(args):
    try:
        task = load(args.dir, args.issue_key)
    except (ValueError, OSError) as error:
        if args.cmd in ('archive', 'clean', 'cleanup-preflight'):
            from workflow import station_clean_view
            station_clean_view.emit({'status': 'needs_attention', 'problems': [str(error)],
                'boundary': '先回读原操作；未完成不报告已释放'}, details=getattr(args, 'details', False))
        else:
            print('错误：%s' % error, file=sys.stderr)
        return 2
    if task is None:
        print("无任务状态。")
        return 0
    print("任务：%s（%s）" % (task["issue_key"], task["task_class"]))
    print("run：%s" % (task.get("run_id") or "旧状态未记录"))
    print("任务结果：%s（工位仍占用）" % task.get("outcome", "in_progress"))
    print("阶段：%s" % task["stage"])
    if task.get("pending"):
        p = task["pending"]
        print("⚠ pending 门禁（%s @ %s）：%s" % (p["stage"], p["ts"], p["reason"]))
    if task.get("facts"):
        print("已记录事实：")
        for k, v in task["facts"].items():
            print("  - %s: %s" % (k, v))
    if task.get("repositories"):
        print("任务仓库：")
        for item in task["repositories"]:
            print(
                "  - %s：%s -> %s"
                % (item["repository"], item["base_branch"], item["work_branch"])
            )
    _print_next(task, args.dir)
    return 0


def cmd_replan(args):
    from workflow import station_replan
    if args.replan_action == "prepare":
        with task_store.task_state_lock(args.dir, execution=False):
            result = station_replan.prepare(args.dir, args.issue_key, args.expected_run_id,
                                            json.loads(Path(args.input).read_text(encoding="utf-8")))
    elif args.replan_action == "apply":
        readback = (json.loads(Path(args.withdrawal_readback).read_text(encoding="utf-8"))
                    if args.withdrawal_readback else None)
        result = station_replan.apply(args.dir, args.issue_key, args.expected_run_id,
                                      args.expected_revision, args.operation_id,
                                      json.loads(Path(args.input).read_text(encoding="utf-8")), args.decision_ref, readback)
    else:
        result = station_replan.abort(args.dir, args.issue_key, args.expected_run_id, args.operation_id, args.decision_ref)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 2 if args.replan_action == "apply" and result["status"] != "done" else 0


def main():
    class StrictArgumentParser(argparse.ArgumentParser):
        def __init__(self, *args, **kwargs):
            kwargs["allow_abbrev"] = False
            super().__init__(*args, **kwargs)

    parser = StrictArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    data = sub.add_parser('data', help='任务模块的依赖诊断与受控格式修补')
    data_children = data.add_subparsers(dest='data_action', required=True)
    for action in ('inspect', 'preview', 'apply'):
        child = data_children.add_parser(action)
        child.add_argument('--dir', default='.')
        if action != 'inspect':
            child.add_argument('--input', required=True)
        if action == 'apply':
            child.add_argument('--proposal-digest', required=True)
            child.add_argument('--decision-ref', required=True)
            child.add_argument('--writers-stopped', action='store_true')
        child.set_defaults(func=task_store.data_command)

    replan = sub.add_parser("replan", help="同一 run 内修订方案并返回 design_review，保留源码与 PR")
    children = replan.add_subparsers(dest="replan_action", required=True)
    for action in ("prepare", "apply", "abort"):
        child = children.add_parser(action)
        child.add_argument("--dir", default=".")
        child.add_argument("--issue-key", required=True)
        child.add_argument("--expected-run-id", required=True)
        if action != "abort":
            child.add_argument("--input", required=True)
        if action != "prepare":
            child.add_argument("--operation-id", required=True)
            child.add_argument("--decision-ref", required=True)
        if action == "apply":
            child.add_argument("--expected-revision", type=int, required=True)
            child.add_argument("--withdrawal-readback", help="工位准备完成后、提交撤回前采集的原生 GitHub 回读 JSON")
        child.set_defaults(func=cmd_replan)

    p = sub.add_parser("takeover")
    p.add_argument('--update-current-ref', help='本次继续旧版选择的原完整 SHA，由入口消费')
    p.add_argument('--update-target-ref', help='本次继续旧版选择的目标完整 SHA，由入口消费')
    p.add_argument("--issue-key", required=True)
    p.add_argument("--task-class", required=True)
    p.add_argument("--jira-input", help="原生 Jira 类型回读：site/source_ref/issue，含 id/key、project 与 issuetype")
    p.add_argument("--version", required=True, help="主仓工程分支；TapData 为 tapdata/tapdata 分支，非连接器版本")
    p.add_argument("--profile", default="full-application")
    p.add_argument("--optional-repository", action="append", default=[])
    p.add_argument("--explicit-branch", action="append", default=[])
    p.add_argument("--continuation-input")
    p.add_argument("--operation-id", required=True)
    p.add_argument("--expected-revision", required=True, type=int)
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_takeover)
    p = sub.add_parser("takeover-correct", help="更正未冻结接管的版本及逐仓分支，然后沿原 run/op 继续")
    p.add_argument("--issue-key", required=True)
    p.add_argument("--expected-run-id", required=True)
    p.add_argument("--operation-id", required=True)
    p.add_argument("--expected-revision", required=True, type=int)
    p.add_argument("--expected-request-digest", required=True)
    p.add_argument("--version", required=True, help="正确的主仓工程分支")
    p.add_argument("--explicit-branch", action="append", default=[], help="完整的逐仓覆盖集合，repository=branch")
    p.add_argument("--decision-ref", required=True, help="已有用户分支更正决定的来源，无需重复确认")
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_takeover_correct)
    p = sub.add_parser('handoff-continuations', help='从已回读的接续正文提取现有 takeover 输入，不导入阶段或授权')
    p.add_argument('--input', required=True)
    p.add_argument('--expected-digest', required=True)
    p.add_argument('--dir', default='.')
    p.set_defaults(func=cmd_handoff_continuations)
    p = sub.add_parser('handoff-restore', help='核实源码和必要材料后接回方案进度，不复制旧阶段或 PASS')
    p.add_argument('--input', required=True)
    p.add_argument('--expected-digest', required=True)
    p.add_argument('--expected-run-id', required=True)
    p.add_argument('--expected-revision', type=int, required=True)
    p.add_argument('--source-ref', required=True)
    p.add_argument('--decision-ref', required=True)
    p.add_argument('--evidence', help='原生取回必要材料后的文件引用列表')
    p.add_argument('--dir', default='.')
    p.set_defaults(func=cmd_handoff_restore)
    for kind in ("archive", "clean"):
        p = sub.add_parser(kind)
        p.add_argument("--issue-key", required=True)
        p.add_argument("--expected-run-id", required=True)
        p.add_argument("--expected-revision", required=True, type=int)
        p.add_argument("--operation-id", required=True)
        p.add_argument("--input", required=True)
        p.add_argument("--dir", default=".")
        p.add_argument("--details", action="store_true")
        p.add_argument("--jira-readback", help="原生 Jira 回读 JSON；不执行网络写入")
        p.set_defaults(func=cmd_lifecycle)
    p = sub.add_parser('cleanup-readback', help='核验清理成果更正的原生 Jira 回读，不重做本地清理')
    p.add_argument('--dir', default='.')
    p.add_argument('--operation-id', required=True)
    p.add_argument('--input', required=True)
    p.set_defaults(func=cmd_cleanup_readback)
    p = sub.add_parser("cleanup-plan")
    p.add_argument("--issue-key", required=True)
    p.add_argument("--expected-run-id", required=True)
    p.add_argument("--dir", default=".")
    p.add_argument('--scope', choices=('task', 'station'), default='task')
    p.set_defaults(func=cmd_cleanup_plan)
    p = sub.add_parser("cleanup-preflight", help="只读展示任务状态与清理范围，供用户决定是否继续")
    p.add_argument("--issue-key", required=True)
    p.add_argument("--expected-run-id", required=True)
    p.add_argument("--dir", default=".")
    p.add_argument('--details', action='store_true')
    p.add_argument('--scope', choices=('task', 'station'), default='task')
    p.set_defaults(func=cmd_cleanup_preflight)
    p = sub.add_parser("source-readiness", help="编码前刷新引用、检查工作区及分支关系")
    p.add_argument("--issue-key", required=True)
    p.add_argument("--expected-run-id", required=True)
    p.add_argument("--confirm-digest")
    p.add_argument("--decision-ref")
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_source_readiness)
    p = sub.add_parser("record")
    p.add_argument("--issue-key")
    p.add_argument("--key", required=True)
    value = p.add_mutually_exclusive_group(required=True)
    value.add_argument("--value")
    value.add_argument("--input", help="项目声明的方案事实 JSON 对象文件")
    p.add_argument("--force", action="store_true", help="允许记录清单外的自定义 fact key")
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_record)

    p = sub.add_parser("issue-versions")
    p.add_argument("--issue-key", required=True)
    p.add_argument("--expected-run-id", required=True)
    p.add_argument("--input", required=True)
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_issue_versions)

    p = sub.add_parser("repair-strategy")
    strategy_sub = p.add_subparsers(dest="repair_strategy_cmd", required=True)
    listing = strategy_sub.add_parser("list")
    listing.add_argument("--dir", default=".")
    listing.set_defaults(func=cmd_repair_strategy_list)
    showing = strategy_sub.add_parser("show")
    showing.add_argument("--issue-key", required=True)
    showing.add_argument("--json", action="store_true")
    showing.add_argument("--dir", default=".")
    showing.set_defaults(func=cmd_repair_strategy_show)
    setting = strategy_sub.add_parser("set")
    setting.add_argument("--issue-key", required=True)
    setting.add_argument("--expected-run-id", required=True)
    setting.add_argument("--id", required=True)
    setting.add_argument("--note")
    setting.add_argument("--dir", default=".")
    setting.set_defaults(func=cmd_repair_strategy_set)
    clearing = strategy_sub.add_parser("clear")
    clearing.add_argument("--issue-key", required=True)
    clearing.add_argument("--expected-run-id", required=True)
    clearing.add_argument("--dir", default=".")
    clearing.set_defaults(func=cmd_repair_strategy_clear)

    p = sub.add_parser("snapshot")
    p.add_argument("--issue-key", required=True)
    p.add_argument("--expected-run-id", required=True)
    p.add_argument("--input", required=True)
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("next")
    p.add_argument("--issue-key", required=True)
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_next)

    p = sub.add_parser("checklist")
    p.add_argument("--issue-key")
    p.add_argument("--task-class", default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_checklist)

    p = sub.add_parser("branch")
    p.add_argument("--repo", required=True)
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_branch)

    p = sub.add_parser("repository")
    repository_sub = p.add_subparsers(dest="repository_cmd", required=True)
    add = repository_sub.add_parser("add")
    add.add_argument("--issue-key")
    add.add_argument("--repo", required=True)
    add.add_argument("--work-branch", help="仅续办既有分支时需要；新分支由工位 git_name 和当前 run 自动生成")
    add.add_argument("--base-branch", required=True)
    add.add_argument("--operation-id", required=True)
    add.add_argument("--expected-revision", required=True, type=int)
    add.add_argument("--expected-head")
    add.add_argument("--existing-pr-input", help="接管后才发现既有 PR 时，提供可核验的原生 PR 回读材料")
    add.add_argument("--scope", required=True)
    add.add_argument("--verification", required=True)
    add.add_argument("--dir", default=".")
    add.set_defaults(func=cmd_repository_add)
    amend = repository_sub.add_parser("amend")
    amend.add_argument("--issue-key")
    amend.add_argument("--repo", required=True)
    amend.add_argument("--operation-id", required=True)
    amend.add_argument("--expected-revision", required=True, type=int)
    amend.add_argument("--expected-binding-digest", required=True)
    amend.add_argument("--expected-head", required=True)
    amend.add_argument("--scope", required=True)
    amend.add_argument("--verification", required=True)
    amend.add_argument("--decision-ref", required=True)
    amend.add_argument("--dir", default=".")
    amend.set_defaults(func=cmd_repository_amend)
    listing = repository_sub.add_parser("list")
    listing.add_argument("--issue-key")
    listing.add_argument("--dir", default=".")
    listing.set_defaults(func=cmd_repository_list)
    context = repository_sub.add_parser("context")
    context.add_argument("--issue-key")
    context.add_argument("--json", action="store_true")
    context.add_argument("--full", action="store_true", help="包括完整操作回执；默认只展示身份和步骤进度")
    context.add_argument("--dir", default=".")
    context.set_defaults(func=cmd_repository_context)
    record = repository_sub.add_parser("record-result")
    record.add_argument("--issue-key")
    record.add_argument("--repo", required=True)
    record.add_argument("--pr", help="PR 正整数编号，例如 3615；不接受完整 URL")
    record.add_argument("--ci")
    record.add_argument("--delivery-input")
    record.add_argument("--repair-delivery-digest")
    record.add_argument("--decision-ref")
    record.add_argument("--dir", default=".")
    record.set_defaults(func=cmd_repository_record)
    p = sub.add_parser("advance")
    p.add_argument("--issue-key")
    p.add_argument("--expected-stage", required=True, choices=STAGES)
    p.add_argument("--note", required=True)
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_advance)

    p = sub.add_parser("block")
    p.add_argument("--issue-key")
    p.add_argument("--reason", required=True)
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_block)

    p = sub.add_parser("status")
    p.add_argument("--issue-key")
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("interaction-path")
    p.add_argument("--issue-key")
    p.add_argument("--expected-run-id", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--dir", default=".")
    p.add_argument('--purpose', choices=('development', 'takeover'), default='development',
                   help='takeover 仅准备归属回读/旧协调退役输入，仍核验本地执行占用和当前 run')
    p.add_argument('--operation-id')
    p.add_argument('--expected-revision', type=int)
    p.add_argument('--expected-plan-digest')
    p.set_defaults(func=cmd_interaction_path)

    p = sub.add_parser("runtime-path", help="只读核验当前 run 的受管 runtime 子路径")
    p.add_argument("--issue-key", required=True)
    p.add_argument("--expected-run-id", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--dir", default=".")
    p.set_defaults(func=cmd_runtime_path)

    for command in ("record", "advance", "block"):
        sub.choices[command].add_argument("--expected-run-id", required=True)
    for command in ("add", "amend", "record-result"):
        repository_sub.choices[command].add_argument("--expected-run-id", required=True)
    from workflow import jira_coordination
    p = sub.add_parser('coordination', help='旧协调记录状态与受控退役；不再写协调评论')
    p.add_argument('coordination_action', choices=('status', 'retire'))
    p.add_argument('--dir', default='.')
    p.add_argument('--input', help='旧未知写入的逐项原生回读')
    p.add_argument('--conflict-check-ref')
    p.add_argument('--decision-ref')
    p.set_defaults(func=jira_coordination.command)
    from workflow import execution
    p = sub.add_parser("execution", help="本地会话写入保护；远端归属使用四项 Jira 标记")
    p.add_argument("execution_action", choices=("status", "claim", "heartbeat"))
    p.add_argument("--dir", default=".")
    p.add_argument("--executor")
    p.add_argument("--expected-control-digest", help="status 回读的占用摘要；绑定接管者及最后活动时间")
    p.add_argument("--conflict-check-ref", help="原执行者已停写、在途操作已核实的依据")
    p.add_argument("--decision-ref", help="本地交接决定来源；不能代替 Jira 协调核验")
    p.set_defaults(func=execution.command)

    args = parser.parse_args()
    try:
        task_store.station_project(args.dir)
        task_store.read_current(args.dir)
        return args.func(args)
    except ValueError as error:
        print("错误：%s" % error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

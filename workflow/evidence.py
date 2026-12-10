#!/usr/bin/env python3
"""AgenticOps 证据总结：汇总任务状态、门禁审计和 CI 记录。

输出到 stdout（markdown）。检查项事实与用户处置分别呈现，不把本地记录当作
外部认证。启用质量检查时由 quality.py draft/confirm/prepare_write/receipt/readback
管理回写恢复；外部发送仍由 Agent 原生工具执行。Jira 状态不由本工具改变。

用法：
  python3 workflow/evidence.py --issue-key TAP-123 [--dir .] [--verification "实际执行的验证命令及结果"]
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
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from workflow import ci, project_rules, quality, quality_write, task_store  # noqa: E402
from workflow import verification as verification_materials  # noqa: E402


def load_json(path):
    if path.is_file():
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    return None


def load_events(path):
    events = []
    if path.is_file():
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                line = line.strip()
                if line:
                    try:
                        event = json.loads(line)
                        if not isinstance(event, dict):
                            raise ValueError("门禁事件必须是 JSON 对象，保留现场，不能生成证据")
                        events.append(event)
                    except json.JSONDecodeError as error:
                        raise ValueError("门禁事件损坏，保留现场，不能静默省略") from error
    return events


def _admission_coverage(task, spec):
    """准入必填项覆盖情况：齐备就一行带过，缺项必须显式列出。"""
    try:
        cls = project_rules.class_spec(spec, task.get("task_class"))
    except ValueError:
        return []
    facts = task.get("facts") or {}
    missing = project_rules.missing_required(spec, task.get("task_class"), facts)
    lines = [""]
    total = len(cls.get("required_facts", []))
    if missing:
        lines.append("*准入必填项*：%d/%d 齐备，仍缺：%s"
                     % (total - len(missing), total, "、".join(f["label"] for f in missing)))
    else:
        lines.append("*准入必填项*：%d/%d 齐备（%s）"
                     % (total, total, "、".join(f["label"] for f in cls.get("required_facts", []))))
    return lines


def build_summary(task, auth, events, ci_states, spec, verification=None, quality_report=None, sync_warnings=None, *, quality_rules=None):
    lines = []
    issue = (task or {}).get("issue_key", "（未初始化任务）")
    lines.append("### AI 执行证据总结：%s" % issue)
    lines.append("")
    lines.append("检查边界：Workflow 核验本地流程条件；原生 Git/Jira/PR 不逐次经过 AgenticOps。历史 Gate 审计不代表本次外部调用已被授权核验。")
    lines.append("")

    if task:
        lines.append("*任务类型*：%s　*当前阶段*：%s" % (task.get("task_class"), task.get("stage")))
        lines.append("")
        lines.append("*阶段轨迹*：")
        for h in task.get("history", []):
            if h.get("event") == "advance":
                lines.append("- %s 进入 %s：%s" % (h.get("ts"), h.get("stage"), h.get("note")))
            elif h.get("event") == "block":
                lines.append("- %s 阻塞：%s" % (h.get("ts"), h.get("reason")))
        if task.get("facts"):
            lines.append("")
            lines.append("*已记录事实（不代表用户确认）*：")
            for k, v in task["facts"].items():
                if k == "jira_snapshot":
                    lines.append("- Jira 初始快照来源：%s（完整快照保存在本地）" % v.get("source_ref", "未记录"))
                    continue
                if k == "issue_version_plan":
                    lines.append("- 本地版本：%s；实施分支：%s；后续：%s" % (
                        "、".join(item["name"] for item in v.get("versions", [])),
                        v.get("primary_branch", "待确认"), v.get("release_follow_up", "待确认")))
                    continue
                lines.append("- %s：%s" % (k, v))
        lines.extend(_admission_coverage(task, spec))
        lines.append("")

    if auth:
        lines.append(
            "*执行授权*：%s（计划 %s，状态 %s）"
            % (
                auth.get("agentic_run_id"),
                auth.get("approved_plan_version"),
                auth.get("status"),
            )
        )
        lines.append("*授权仓库*：")
        for repository in auth.get("repositories", []):
            lines.append(
                "- %s：%s -> %s；范围：%s；验证：%s"
                % (
                    repository.get("repository"),
                    repository.get("base_branch"),
                    repository.get("work_branch"),
                    repository.get("approved_scope"),
                    repository.get("verification_method"),
                )
            )
        lines.append("")

    if task and task.get("repositories"):
        lines.append("*各仓库交付结果*：")
        for repository in task["repositories"]:
            lines.append(
                "- %s：PR %s；CI %s"
                % (
                    repository.get("repository"),
                    repository.get("pull_request") or "未记录",
                    repository.get("ci") or "未记录",
                )
            )
        lines.append("")

    if verification:
        lines.append("*验证结果*：%s" % verification)
        lines.append("")

    if events:
        decisions = Counter(e.get("decision") for e in events)
        lines.append(
            "*门禁审计（任务累计记录）*：共 %d 次判定（放行 %d / 请求确认 %d / 拒绝 %d）"
            % (len(events), decisions.get("allow", 0), decisions.get("ask", 0), decisions.get("deny", 0))
        )
        denied = [e for e in events if e.get("decision") == "deny"]
        if denied:
            lines.append("*被拒绝的操作*（记录门禁判定，不证明操作未曾执行）：")
            for e in denied:
                lines.append("- %s：%s" % (e.get("operations"), e.get("note", "")[:120]))
        lines.append("")

    for st in ci_states:
        last = st.get("history", [])[-1] if st.get("history") else {}
        lines.append(
            "*CI（%s PR #%s）*：最近记录 %s；Head %s；观察时间 %s" % (
                st.get("repository", "未知仓库"), st.get("pr"), last.get("verdict", "无记录"),
                last.get("head", "未知"), last.get("ts", "未知"))
        )
    if ci_states:
        lines.append("")

    if quality_report:
        ctx = quality_report["context"]
        for repository, records in quality_report.get("verification", {}).items():
            for kind, entry in records.items():
                problems = verification_materials.material_problems(
                    entry, repository, kind, ctx, quality_rules, check_dispositions=False)
                if problems:
                    lines.append("*验证材料已失效 %s / %s*：%s" % (repository, kind, "；".join(problems)))
                    continue
                data = entry["data"]
                lines.append("*验证材料 %s / %s*：代码 %s；来源 %s" %
                             (repository, kind, data["target_revision"], data["source_ref"]))
                for item in data.get("results", []):
                    lines.append("- 范围 %s：%s；用例 %s，失败 %s，错误 %s，跳过 %s；报告 %s；缺口处置 %s" %
                                 (item["scope"], item["result"], item.get("tests", "未知"), item.get("failures", "未知"),
                                  item.get("errors", "未知"), item.get("skipped", "未知"), item["report_ref"], item.get("decision") or "无"))
        for key, problem in ctx.get("failures", {}).items():
            lines.append("*失败 %s*：%s；归因 %s；累计 %s/%s 轮；状态 %s；决定 %s" %
                         (key, problem["label"], problem["attribution"], problem["attempts"], problem["limit"],
                          problem["status"], problem["decisions"]))
        lines.append("*质量检查（run %s，revision %s）*：" % (quality_report["run_id"], quality_report["revision"]))
        for key, item in quality_report["items"].items():
            plan = item["plan"]
            decision = (item.get("decision") or {}).get("decision", {})
            lines.append("- %s：%s / %s / %s；用户处置 %s（%s）；理由：%s" % (
                key, plan["case_ref"], plan["method"], plan["timing"], decision.get("outcome", "待决定"),
                "有效" if item["decision_valid"] else "未确认或已失效", decision.get("reason", "未记录")))
            lines.append("  - 用例版本 %s；目标代码 %s；范围 %s；预期 %s（%s）；方案%s选择" % (
                plan["case_version"], plan["target_revision"], plan["scope"], plan["criterion"],
                plan["expected_result"], "已" if item["selected"] else "尚未有效"))
            executions = quality_write.publication_executions(item, ctx)
            historical_count = len(item["executions"]) - len(executions)
            if historical_count:
                lines.append("  - 有 %d 条历史执行不适用当前验证，原始记录保留在质量日志。" % historical_count)
            for execution in executions:
                lines.append("  - 执行 %s：原始 %s，来源 %s，版本 %s，证据 %s；环境 %s；观察 %s（%s）" % (
                    execution["id"], execution["raw_result"], execution["origin"],
                    execution["target_revision"], execution["source_ref"], execution["environment"],
                    execution["observation"], execution["observed_at"]))
            if decision.get("proof"):
                p = decision["proof"]
                lines.append("  - 决定者 %s；来源 %s / %s（%s）；选择执行 %s" % (
                    p["actor"], p["source"], p["reference"], p["at"], decision.get("evidence_id", "无")))
            if decision.get("owner"):
                lines.append("  - 责任人 %s；后续 %s；期限 %s" % (
                    decision["owner"], decision.get("follow_up", "未记录"), decision.get("deadline", "未设置")))
        for cp, view in quality_report["checkpoints"].items():
            lines.append("- 检查点 %s：%s；未到期 %s" % (
                cp, "已记录处置" if view["reviewed"] else "待核对", ", ".join(view["not_due"]) or "无"))
            decision = (view.get("decision") or {}).get("decision", {})
            if decision:
                p = decision["proof"]
                lines.append("  - %s：%s；决定者 %s；来源 %s（%s）；责任人 %s；后续 %s；期限 %s" % (
                    decision["outcome"], decision["reason"], p["actor"], p["reference"], p["at"],
                    decision.get("owner", "不适用"), decision.get("follow_up", "不适用"), decision.get("deadline", "未设置")))
        lines.append("")
    lines.append("执行过程被跳过的处理与警告：")
    for warning in sync_warnings or []:
        lines.append("- %s [%s]：%s；%s（run %s）" % (
            warning["kind"], warning["status"], warning["reason"], warning["recovery"], warning["run_id"]))
    if not sync_warnings:
        lines.append("- 无已记录的同步待办。")
    lines.append("*边界声明*：以上是本地执行记录及导入证据；合并、发布和 Jira 状态以外部回读为准。用户接受风险不等于测试通过。")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", default=".")
    parser.add_argument("--issue-key")
    parser.add_argument("--verification", default=None)
    args = parser.parse_args()

    try:
        task_store.station_project(args.dir)
        issue = task_store.resolve_issue(args.dir, args.issue_key)
    except ValueError as error:
        print("错误：%s" % error, file=sys.stderr)
        return 2
    try:
        task_dir = task_store.task_directory(args.dir, issue)
        task = task_store.read_task(args.dir, issue)
        auth = load_json(task_store.authorization_path(args.dir, issue))
        events = load_events(task_dir / "events.jsonl")
        ci_states = ci.current_states(args.dir, task)
        spec = project_rules.load_admission(station=args.dir)
        flexible = project_rules.class_spec(spec, task["task_class"]).get("quality_mode") == "recorded_decision"
        if args.verification is not None and not flexible:
            problems = project_rules.check_verification(spec, args.verification)
            if problems:
                raise ValueError("验证结论不合规：" + "；".join(problems))
        rules = quality.config(args.dir, task)
        if flexible and not quality.enabled(task, rules):
            raise ValueError("当前任务启用了质量处置，但缺少匹配的质量配置")
        quality_report = (quality.report(quality.load(args.dir, task), rules, quality.context(args.dir, task), base=args.dir, task=task)
                          if quality.enabled(task, rules) else None)
        from workflow import external_sync
        summary = build_summary(task, auth, events, ci_states, spec,
                                verification=args.verification, quality_report=quality_report,
                                sync_warnings=external_sync.warnings(args.dir, task, quality_report), quality_rules=rules)
    except (ValueError, OSError, KeyError, TypeError) as error:
        print("拒绝生成证据：%s" % error, file=sys.stderr)
        return 4
    hits = project_rules.scan_sensitive(spec, summary)
    if hits:
        print("拒绝生成证据：命中敏感内容规则（当前 Project admission.json evidence_rules）",
              file=sys.stderr)
        for lineno, line, reason in hits:
            print("  第 %d 行：%s（正文已隐藏）" % (lineno, reason), file=sys.stderr)
        print("请先修正任务事实/验证文本中的敏感内容再重跑；不要手工删改本工具输出。",
              file=sys.stderr)
        return 4

    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())

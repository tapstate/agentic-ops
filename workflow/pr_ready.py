#!/usr/bin/env python3
"""只读提审预检及 GitHub Ready for review 回读；不调用 GitHub 写入。"""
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
from datetime import datetime
from urllib.parse import urlsplit
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from workflow import ci, jira_status, jira_tests, quality, repository_delivery, task_store, verification  # noqa: E402


def _jira_test_tasks(path, issue_key, rules):
    document = jira_status.read_input(path)
    problems, tasks, ignored = jira_tests.linked_tests(document, issue_key, rules)
    return problems, document["source_ref"], tasks, ignored


def jira_test_tasks(path, issue_key, rules):
    """兼容既有调用：返回 problems、source_ref、受管 Test。"""
    problems, source_ref, tests, _ = _jira_test_tasks(path, issue_key, rules)
    return problems, source_ref, tests


def linked_test_confirmation_problems(base, task, rules, tests):
    if not rules["pr_ready"].get("require_user_confirmation_per_linked_test"):
        return []
    report = quality.report(quality.load(base, task), rules, quality.context(base, task), base=base, task=task)
    return jira_tests.confirmation_problems(report, tests, rules)


def quality_problems(base, task, rules, snapshot=None):
    ctx = quality.context(base, task)
    try:
        ctx = jira_tests.with_snapshot(ctx, snapshot, rules)
    except ValueError as error:
        return ["Jira 测试状态回读无法核验：" + str(error)]
    result = quality.report(quality.load(base, task), rules, ctx, base=base, task=task)
    accepted = set(rules["pr_ready"]["accepted_outcomes"])
    problems = []
    for checkpoint in rules["pr_ready"]["required_checkpoints"]:
        view = result["checkpoints"].get(checkpoint)
        if not view or not view["reviewed"]:
            problems.append("任务检查点 %s 尚未有效确认" % checkpoint)
            continue
        outcome = quality.checkpoint_outcome(view)
        if outcome not in accepted:
            problems.append("任务检查点 %s 的处置为 %s，不满足 PR Ready" % (checkpoint, outcome or "缺失"))
        if checkpoint == rules["pr_ready"]["required_checkpoints"][-1] and outcome != "accept":
            problems.append("关联用例验收检查点必须由用户确认通过，不能以不适用或风险处置进入 PR Ready")
    final_checkpoint = rules["pr_ready"]["required_checkpoints"][-1]
    due = set(result["checkpoints"][final_checkpoint]["due"])
    for key in due:
        item = result["items"][key]
        decision = ((item.get("decision") or {}).get("decision") or {})
        if not quality.item_accepted(item, accepted):
            problems.append("任务检查项 %s 未通过或未明确不适用" % key)
    return problems


def local_head(repository):
    worktree = repository.get("worktree") or {}
    if worktree.get("status") == "prepared":
        try:
            return quality.git_revision(worktree["path"])
        except (ValueError, OSError):
            return ""
    return worktree.get("final_revision") or ""


def submission_input(base, task):
    path = task_store.interaction_path(base, task["issue_key"], task["run_id"], "pr-ready-input.json")
    if not path.exists():
        return {"checks_exceptions": [], "pull_requests": []}
    packet = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(packet, dict) or packet.get("schema_version") != 1
            or packet.get("issue_key") != task["issue_key"] or packet.get("run_id") != task["run_id"]):
        raise ValueError("提审证据任务、run 或版本不匹配")
    known = {r["repository"]: str(r.get("pull_request")) for r in task.get("repositories", [])}
    withdrawn = task_store.withdrawn_repositories(task)
    for kind in ("checks_exceptions", "pull_requests"):
        rows = packet.get(kind, [])
        if not isinstance(rows, list):
            raise ValueError("提审证据必须是列表")
        seen = set()
        current_rows = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("提审证据必须是对象")
            repo = row.get("repository")
            pr = row.get("pr") if kind == "checks_exceptions" else row.get("number")
            if isinstance(repo, str) and any(str(pr) == str(item["number"])
                                             for item in withdrawn.get(repo, {}).get("pull_requests", [])):
                continue
            binding = task.get("task_repositories", {}).get(repo, {}) if isinstance(repo, str) else {}
            if (isinstance(repo, str) and repo in known and str(pr) != known[repo]
                    and any(str(item.get("pr")) == str(pr) for item in binding.get("deliveries", []))):
                continue
            if not isinstance(repo, str) or repo not in known or str(pr) != known[repo] or repo in seen:
                raise ValueError("提审证据仓库、PR 不匹配或重复")
            seen.add(repo)
            current_rows.append(row)
            if kind == "checks_exceptions":
                if not isinstance(row.get("proof"), dict):
                    raise ValueError("Checks 例外缺少真实决定来源")
                quality.check_proof(row["proof"])
                if (row.get("decision") != "accept_checks_and_submit"
                        or not isinstance(row.get("reason"), str) or not row["reason"].strip()):
                    raise ValueError("Checks 例外必须说明具体缺口与提审决定")
        packet[kind] = current_rows
    from workflow import project_rules
    if project_rules.scan_sensitive(project_rules.load_admission(station=base), json.dumps(packet, ensure_ascii=False)):
        raise ValueError("提审证据含敏感内容")
    return packet


def checks_digest(latest):
    """绑定实际检查集合；刷新时间改变不使同一缺口决定失效。"""
    return quality.digest({k: latest.get(k) for k in ("head", "verdict", "checks", "failing")})


def ci_problems(base, task, packet=None):
    packet = (submission_input(base, task_store.read_task(base, task["issue_key"]))
              if task.get("issue_key") else {"checks_exceptions": []}) if packet is None else packet
    exceptions = {r["repository"]: r for r in packet["checks_exceptions"]}
    states = ci.current_states(base, task)
    by_pull_request = {(state["repository"], str(state["pr"])): state for state in states}
    problems = []
    for repository in task.get("repositories", []):
        name = repository["repository"]
        pr = repository.get("pull_request")
        if not pr:
            problems.append("仓库 %s 尚未记录 PR" % name)
            continue
        state = by_pull_request.get((name, str(pr)))
        if not state or state.get("pr") != str(pr) or not state.get("history"):
            problems.append("仓库 %s 的 PR %s 尚无当前 run 的 Checks 记录" % (name, pr))
            continue
        latest = state["history"][-1]
        if latest.get("verdict") != "success":
            exception = exceptions.get(name, {})
            if (latest.get("verdict") not in ("none", "start_timeout", "skipped", "failure")
                    or exception.get("head") != latest.get("head")
                    or exception.get("checks_digest") != checks_digest(latest)):
                problems.append("仓库 %s 的 PR Checks 未全部明确成功且无有效具体例外（%s）" % (name, latest.get("verdict") or "未知"))
        head = local_head(repository)
        if ":worktree:" in head:
            problems.append("仓库 %s 存在未提交修改，不能进入 PR Ready" % name)
        elif not head or latest.get("head") != head:
            problems.append("仓库 %s 的 PR Checks Head 与当前任务代码不一致" % name)
    return problems


def submission_status(task, packet):
    observed = {r["repository"]: r for r in packet["pull_requests"]}
    results = []
    for repository in task.get("repositories", []):
        name, pr = repository["repository"], repository.get("pull_request")
        row = observed.get(name, {})
        errors = []
        host = (repository.get("authorized_endpoint") or "github.com/" + name).split("/", 1)[0]
        url = urlsplit(row.get("url") if isinstance(row.get("url"), str) else "")
        if (url.scheme != "https" or url.netloc.lower() != host.lower()
                or url.path.lower() != "/%s/pull/%s" % (name.lower(), pr) or url.query or url.fragment
                or type(row.get("number")) is not int or str(row["number"]) != str(pr)):
            errors.append("PR 身份未回读确认")
        head = local_head(repository)
        if not quality.exact_commit(head) or row.get("headRefOid") != head:
            errors.append("PR Head 与当前代码不一致")
        if row.get("state") != "OPEN":
            errors.append("PR 未回读为 OPEN")
        if row.get("isDraft") is not False:
            errors.append("PR 未回读为 GitHub Ready for review")
        try:
            observed_at = row.get("observed_at")
            if not isinstance(observed_at, str):
                raise ValueError("missing time")
            timestamp = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
            if timestamp.tzinfo is None or not isinstance(row.get("source_ref"), str) or not row["source_ref"].strip():
                raise ValueError("missing source")
        except (ValueError, TypeError):
            errors.append("回读缺少来源或带时区时间")
        results.append({"repository": name, "pr": pr, "head": head, "confirmed": not errors,
                        "problems": errors, "source_ref": row.get("source_ref")})
    return results


def check(base, issue_key, jira_input):
    return check_snapshot(base, issue_key, jira_status.read_input(jira_input))


def check_snapshot(base, issue_key, snapshot):
    from workflow import external_sync, repair_delivery
    task = task_store.read_task(base, issue_key)
    rules = quality.config(base, task)
    if not rules or not isinstance(rules.get("pr_ready"), dict):
        raise ValueError("当前 Project 未配置 PR Ready 验收")
    packet = submission_input(base, task)
    context = quality.context(base, task)
    model = quality.replay(quality.load(base, task), context)
    delivery_task = task
    if rules.get("change_only_pr"):
        delivery_task = dict(task, repositories=[repo for repo in task.get("repositories", [])
            if not verification.unchanged_repository(context["repositories"][repo["repository"]])])
    bindings = task.get("task_repositories", {})
    merged = []
    pending = []
    for repo in delivery_task.get("repositories", []):
        binding = bindings.get(repo["repository"])
        delivery = repository_delivery.current(binding, local_head(repo)) if binding else None
        if delivery:
            merged.append(delivery)
        else:
            pending.append(repo)
    submission_task = dict(delivery_task, repositories=pending)
    source_ref = snapshot["source_ref"]
    linked_problems, linked_tests, ignored_tests = jira_tests.acceptance_tests(base, task, snapshot, rules)
    linked_problems.extend(linked_test_confirmation_problems(base, task, rules, linked_tests))
    impact_problems = repair_delivery.impact_problems(base, task, snapshot.get("issue", {}))
    impact_todo = None
    if task.get("stage") == "ci_validation" and repair_delivery.enabled(task):
        inventory_url = rules["pr_ready"].get("customer_version_inventory")
        if inventory_url:
            impact_problems.extend(repair_delivery.customer_version_problems(
                base, task, inventory_url, snapshot.get("customer_version_inventory")))
        action = external_sync.impact_action(base, task)
        if action.get("status") == "unknown":
            impact_problems.append(action["reason"])
        if impact_problems:
            impact_todo = {"kind": "affected_versions", "issue_key": issue_key, "run_id": task["run_id"],
                           "problems": impact_problems, **action}
    groups = {
        "linked_test_tasks": linked_problems,
        "pr_checks": ci_problems(base, delivery_task, packet),
        "task_checks": quality_problems(base, task, rules, snapshot) + impact_problems,
        "verification": verification.problems(model, context, rules["pr_ready"].get("required_verification", []), rules),
    }
    summaries = {}
    if (rules.get("verification_plan") or {}).get("case_coverage"):
        from bootstrap.product_version import describe, verified_ancestor
        from workflow import project_rules, test_coverage
        try:
            product = project_rules.product_root_from_station(base)
            version = describe(product)
            publication, summaries = test_coverage.publication_problems(
                submission_task, packet, model, context, rules, version, linked_tests=linked_tests,
                historical_version=lambda stamp: verified_ancestor(product, stamp))
        except (ValueError, OSError) as error:
            publication = ["PR 测试总结无法核验：" + str(error)]
        groups["pr_publication"] = publication
    if task.get("stage") != "ci_validation":
        groups["task_checks"].append("本地任务尚未到 ci_validation，不能进入 PR Ready 核对")
    status = jira_status.load_state(base, task)
    status_todos = []
    labels = {"takeover": "In Progress", "tests_passed": "Tests Passed"}
    tests = status["attempts"].get("tests_passed")
    if not tests or tests.get("outcome") not in ("satisfied", "succeeded"):
        for trigger in ("takeover", "tests_passed"):
            if trigger not in jira_status.config(base, task).get("attempts", {}):
                continue
            attempt = status["attempts"].get(trigger)
            if attempt and attempt.get("outcome") in ("satisfied", "succeeded"):
                continue
            status_todos.append("Jira %s 未确认；先复用已有事实补齐并预检，未知写入回读原操作，仅真实缺失决定交研发处理" % labels[trigger])
            if attempt:
                status_todos.extend(item["guidance"] for item in attempt.get("guidance", [])
                                    if item.get("guidance"))
    no_pr_required = bool(rules.get("change_only_pr") and rules.get("allow_no_source_change_plan")
                          and not delivery_task.get("repositories"))
    if rules.get("change_only_pr") and not delivery_task.get("repositories") and not no_pr_required:
        groups["pr_checks"].append("当前任务没有可交付的源码变更；不能以无变更仓库或空 PR 完成功能交付")
    problems = [problem for values in groups.values() for problem in values]
    submissions = submission_status(submission_task, packet)
    preflight_ready = not problems
    ready = preflight_ready and (no_pr_required or bool(merged or submissions)
                                 and all(r["confirmed"] for r in submissions))
    return {"issue_key": issue_key, "run_id": task["run_id"], "source_ref": source_ref,
            "preflight_ready": preflight_ready, "ready": ready,
            "pr_required": not no_pr_required,
            "required_pr_summaries": summaries,
            "submission_status": "not_required" if ready and no_pr_required else "confirmed" if ready else ("pending" if preflight_ready else "blocked"),
            "pull_requests": submissions,
            "merged_deliveries": merged,
            "remaining": [r for r in submissions if not r["confirmed"]],
            "ignored_tests": [{"key": test["key"], "test_type": test["test_type"],
                                "guidance": test["guidance"]} for test in ignored_tests],
            "checks": {key: {"passed": not value, "problems": value} for key, value in groups.items()},
            "jira_status_todos": status_todos,
            "affected_versions_todo": impact_todo,
            "warnings": external_sync.warnings(base, task),
            "next": ("当前候选已回读为 GitHub Ready for review 或已合并；按项目配置同步 Jira，再处理剩余审查和交付。" if ready else
                     "预检通过，按有效授权原生推进剩余 PR 并回读；未知写入先回读，不重建或盲目重发。" if preflight_ready else
                     "处理上述预检问题后重新核对；尚不能报告 PR Ready。")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue-key", required=True)
    parser.add_argument("--jira-input", required=True)
    parser.add_argument("--dir", default=".")
    args = parser.parse_args()
    try:
        task_store.station_project(args.dir)
        issue = task_store.resolve_issue(args.dir, args.issue_key)
        result = check(args.dir, issue, args.jira_input)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ready"] else 3
    except (ValueError, OSError, KeyError, TypeError, json.JSONDecodeError) as error:
        print("错误：%s" % error, file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())

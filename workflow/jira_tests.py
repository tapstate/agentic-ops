#!/usr/bin/env python3
"""从调用方提供的 Jira 快照核对关联 Test；不访问 Jira 或创建用例。"""
from __future__ import annotations

import re
from datetime import datetime, timezone


def valid_test_key(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Z][A-Z0-9_]*-[A-Z0-9]+", value))


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def acceptance_checkpoint(rules):
    """缺省保留旧事件语义；现役项目显式声明关联测试验收检查点。"""
    return (rules.get("tests_passed") or {}).get("checkpoint", "q4-acceptance")


def _policy(rules):
    policy = (rules.get("tests_passed") or {}).get("linked_test_task") or {}
    relations = set(policy.get("relations") or [])
    issue_types = set(policy.get("issue_types") or [])
    if not relations or not issue_types:
        raise ValueError("当前 Project 未配置 Tests Passed 关联 Test 的关系和任务类型")
    return policy, relations, issue_types


def _details(document, withdrawn_keys):
    values = document.get("linked_test_details")
    if not isinstance(values, list):
        return None, ["Jira 快照缺少 linked_test_details；请读取每个关联 Test 的 Test Details，或请用户提供 Test key、Test Type、用例版本引用和 Jira 来源。"]
    by_key, problems = {}, []
    observed_keys = set()
    for value in values:
        if not isinstance(value, dict) or not _text(value.get("key")):
            problems.append("linked_test_details 含缺少 Test key 的记录")
            continue
        key = value["key"].upper()
        if key in withdrawn_keys:
            continue
        if key in observed_keys:
            problems.append("linked_test_details 中 Test %s 重复" % key)
            by_key.pop(key, None)
            continue
        observed_keys.add(key)
        if not _text(value.get("test_type")):
            problems.append("关联 Test %s 无法读取 Test Type；请从 Jira Test Details 补充或请用户提供。" % key)
            continue
        if not _text(value.get("case_version")):
            problems.append("关联 Test %s 缺少 Jira 用例版本引用；请提供 Test 的 updated 时间或 Xray 版本引用。" % key)
            continue
        if not _text(value.get("source_ref")):
            problems.append("关联 Test %s 缺少可回查 Jira 来源。" % key)
            continue
        by_key[key] = dict(value, key=key)
    return by_key, problems


def accepted_it(model, report, ctx, rules, *, ci_ctx=None):
    """Reuse current IT evidence and real acceptance; never infer external Test facts."""
    from workflow import quality, verification, it_manual
    point = report.get("checkpoints", {}).get(acceptance_checkpoint(rules), {})
    if not point.get("reviewed") or point.get("outcome") != "accept" or not point.get("due"):
        return False
    if verification.plan_problems(rules, ctx):
        return False
    rows = verification.plan_rows(rules, ctx)
    if not rows or not (rules.get("verification_plan") or {}).get("case_coverage"):
        return False
    ci_ctx = ctx if ci_ctx is None else ci_ctx
    if verification.problems(model, ctx, ["local"], rules) or verification.problems(model, ci_ctx, ["ci"], rules):
        return False
    policy = it_manual.config(rules)
    # Q4 is cumulative. Its before-fix items remain required by Q4, but cannot prove
    # that the candidate passed an integration scenario.
    candidate_items = [report["items"][key] for key in point["due"]
                       if report["items"][key]["plan"].get("timing") == "after_fix"]
    for item in candidate_items:
        if (item["plan"].get("method") not in ("unit", "integration")
                or item["plan"].get("expected_result") != "PASS"
                or not quality.item_accepted(item, ("accept",))):
            return False
    for row in rows:
        if (row.get("level") == "N/A" or row.get("framework_supported") is not True
                or (policy and it_manual.required(row, policy))):
            return False
        repo, scope = row["repository"], row["scope"]
        revision = ctx["repositories"][repo].get("live_revision", "")
        if not quality.exact_commit(revision):
            return False
        if not any(item["plan"].get("repository") == repo and item["plan"].get("scope") == scope
                   and item["plan"].get("target_revision") == revision for item in candidate_items):
            return False
        for kind in ("local", "ci"):
            data = model.get("verification", {}).get(repo, {}).get(kind, {}).get("data", {})
            verified_revision = ci_ctx["repositories"][repo]["live_revision"] if kind == "ci" else revision
            if data.get("target_revision") != verified_revision:
                return False
            results = [r for r in data.get("results", [])
                       if r.get("scope") == scope and r.get("level") == row["level"]]
            if len(results) != 1:
                return False
            result = results[0]
            if (result.get("result") != "PASS" or type(result.get("tests")) is not int
                    or result["tests"] <= 0 or any(type(result.get(k)) is not int or result[k] != 0
                                                  for k in ("failures", "errors", "skipped"))):
                return False
            coverage = result.get("case_coverage", {})
            cases = coverage.get("cases", [])
            observed_ids = {case.get("id") for case in cases}
            if (coverage.get("status") != "covered" or coverage.get("framework_supported") is not True
                    or len(observed_ids) != len(cases)
                    or not {c["id"] for c in row["cases"]} <= observed_ids
                    or any(c.get("status") != "written" or c.get("result") != "PASS"
                           or not c.get("case_ref") or not c.get("report_ref") for c in cases)):
                return False
    return True


def readback_after(snapshot, run_id, boundary, *, received_at=None):
    try:
        observed = datetime.fromisoformat(snapshot.get("observed_at"))
        return (snapshot.get("run_id") == run_id
                and datetime.fromisoformat(boundary) < observed
                and (received_at is None or observed <= received_at))
    except (ValueError, TypeError):
        return False


def acceptance_tests(base, task, document, rules):
    """Shared live admission for status sync and PR Ready; historical replay stays unchanged."""
    from workflow import jira_status, quality
    withdrawn, status_boundaries = withdrawal_test_scope(base, task)
    withdrawn_keys = {key for keys in withdrawn.values() for key in keys}
    def sufficient_it():
        if jira_status.config(base, task).get("allow_accepted_it_without_test") is not True:
            return False
        state = quality.load(base, task)
        ctx = quality.context(base, task)
        report = quality.report(state, rules, ctx, base=base, task=task)
        return accepted_it(quality.replay(state), report, ctx, rules)

    original = linked_tests(document, task["issue_key"], rules, withdrawn_keys, sufficient_it=sufficient_it)
    stale = []
    received_at = datetime.now(timezone.utc)
    for test in original[1]:
        key = test["key"]
        if key not in status_boundaries or not test.get("status_rule"):
            continue
        if not readback_after(document, task["run_id"], status_boundaries[key], received_at=received_at):
            stale.append("共享 Test %s 须使用本次撤回后采集的 Jira 状态" % key)
    if stale:
        return original[0] + stale, original[1], original[2]
    return original


def plan_test_coverage(items, dependencies):
    """记录依赖声明当时所关联的 Jira Test。"""
    coverage = {}
    for item_id, names in dependencies.items():
        if not names or item_id not in items:
            continue
        key = items[item_id]["plan"]["case_ref"].strip().upper()
        if valid_test_key(key):
            coverage.setdefault(key, set()).update(names)
    return {key: sorted(names) for key, names in coverage.items()}


def withdrawal_test_scope(base, task, state=None):
    """返回专属撤回仓的 Test 归属和共享 Test 的回读时间边界。"""
    from workflow import quality, task_handoff, task_store
    restored = task_handoff.restored_withdrawals(task)
    withdrawn = (restored.keys() | task_store.withdrawn_repositories(task).keys()) - task.get("task_repositories", {}).keys()
    if not withdrawn:
        return {}, {}
    owners = {}
    for name, row in restored.items():
        for key in row.get("jira_test_keys", []):
            owners.setdefault(key, set()).add(name)
    if state is None:
        state = quality.load(base, task)
    legacy_coverage = {}
    for event in task.get("history", []):
        if event.get("event") != "replan":
            continue
        if "jira_test_coverage" in event:
            for key, names in event.get("jira_test_coverage", {}).items():
                owners.setdefault(key, set()).update(names)
        else:
            checks = event.get("request", {}).get("impact", {}).get("cross_repository_checks", {})
            for item_id, names in checks.items():
                legacy_coverage.setdefault(item_id, set()).update(names)
    for event in state["events"]:
        command = event["command"]
        if command["action"] == "item":
            plan = command["payload"]["plan"]
            key = plan["case_ref"].strip().upper()
            if valid_test_key(key):
                ctx = event["context"]
                dependencies = ctx.get("item_dependency_revisions", {}).get(plan["id"], {})
                names = {plan["repository"]} | dependencies.keys()
                if not ctx.get("withdrawn_repositories"):
                    # 旧声明没有用例快照，撤回前同 ID 的 Test 均可能属于联合范围。
                    names.update(legacy_coverage.get(plan["id"], ()))
                owners.setdefault(key, set()).update(names)
    result = {}
    for key, names in sorted(owners.items()):
        if names <= withdrawn:
            for name in names:
                result.setdefault(name, []).append(key)
    boundaries = {}
    for event in task.get("history", []):
        retired = event.get("withdrawn", {}) if event.get("event") == "replan" else {}
        boundary = task_store.replan_evidence_boundary(event) if retired else None
        if boundary is not None or (retired and event.get("evidence_boundary_pending")):
            for key, names in owners.items():
                if names & retired.keys() and not names <= withdrawn:
                    boundaries[key] = boundary
    return result, boundaries


def withdrawn_test_ownership(base, task, state=None):
    return withdrawal_test_scope(base, task, state)[0]


def verified_without_test_links(links, issue_types, withdrawn_keys):
    """Require complete links when proving that there is no Test to validate."""
    for link in links:
        endpoints = [link[key] for key in ("inwardIssue", "outwardIssue") if key in link]
        if not endpoints:
            return False
        for target in endpoints:
            if not isinstance(target, dict) or not _text(target.get("key")):
                return False
            key = target["key"].upper()
            if not valid_test_key(key):
                return False
            if key in withdrawn_keys:
                continue
            fields = target.get("fields")
            kind = fields.get("issuetype") if isinstance(fields, dict) else None
            if not isinstance(kind, dict) or not _text(kind.get("name")) or kind["name"] in issue_types:
                return False
    return True


def linked_tests(document, issue_key, rules, withdrawn_keys=(), *, sufficient_it=None):
    """返回 (problems, managed, ignored)。

    ``linked_test_details`` 是 Agent 从 Jira/Xray 读取后随快照提供的事实，不是本地
    推断字段。每项必须含 key、test_type、case_version 与 source_ref。
    """
    issue = document.get("issue") or {}
    if str(issue.get("key") or "").upper() != issue_key:
        raise ValueError("Jira 验收快照不是当前任务")
    fields = issue.get("fields")
    if not isinstance(fields, dict):
        raise ValueError("Jira 验收快照缺少 issue.fields")
    links = fields.get("issuelinks")
    if not isinstance(links, list):
        return ["Jira 快照缺少 issue.fields.issuelinks；请重新读取缺陷「已链接工作项」或请用户提供当前链接。"], [], []

    _, relations, issue_types = _policy(rules)
    problems = []
    candidates = {}
    invalid_links = set()
    for link in links:
        if not isinstance(link, dict) or not isinstance(link.get("type"), dict):
            problems.append("Jira 已链接工作项格式无效，无法确认关联 Test")
            continue
        if not any(_text(link["type"].get(key)) for key in ("inward", "outward")):
            problems.append("Jira 已链接工作项缺少关系名称，无法确认关联 Test")
            continue
        for direction, relation_key, target_key in (("outward", "outward", "outwardIssue"),
                                                     ("inward", "inward", "inwardIssue")):
            if link["type"].get(relation_key) not in relations:
                continue
            target = link.get(target_key)
            if not isinstance(target, dict):
                problems.append("关联测试任务链接缺少 %sIssue" % direction)
                continue
            if not _text(target.get("key")):
                problems.append("关联测试任务链接缺少工作项 key")
                continue
            key = target["key"].upper()
            if key in withdrawn_keys:
                continue
            target_fields = target.get("fields")
            issue_type = target_fields.get("issuetype") if isinstance(target_fields, dict) else None
            if not isinstance(issue_type, dict) or issue_type.get("name") not in issue_types:
                problems.append("关联任务 %s 不是允许的测试任务类型（期望 %s）" %
                                (target.get("key") or "未知", "、".join(sorted(issue_types))))
                invalid_links.add(key)
                continue
            candidates[key] = target

    # 只在实际链接无受管 Test 且结构可核实的场景复用充分 IT。
    if not candidates and (rules.get("pr_ready") or {}).get("require_linked_test_tasks") is False:
        return problems, [], []
    if not candidates and not problems and sufficient_it:
        if not verified_without_test_links(links, issue_types, withdrawn_keys):
            return ["无法从当前 Jira 链接确认无关联 Test；请核对关联对象、任务类型及测试关系。"], [], []
        if sufficient_it():
            return [], [], []
    detail_by_key, detail_problems = _details(document, withdrawn_keys)
    problems.extend(detail_problems)
    if detail_by_key is None:
        detail_by_key = {}
    if not candidates:
        problems.append("Jira 未返回符合配置的关联 Test；请由用户与 Agent 在「已链接工作项」创建或关联验收用例。")
        return problems, [], []

    type_rules = (rules.get("tests_passed") or {}).get("test_types") or {}
    ignored_rules = (rules.get("tests_passed") or {}).get("ignored_test_types") or {}
    managed, ignored = [], []
    for key in sorted(candidates.keys() - invalid_links):
        detail = detail_by_key.get(key)
        if not detail:
            problems.append("关联 Test %s 未返回 Test Details；请读取 Test Type、用例版本引用和 Jira 来源，或请用户提供。" % key)
            continue
        test_type = detail["test_type"].strip()
        if test_type in ignored_rules:
            ignored.append(dict(candidates[key], test_type=test_type,
                                case_version=detail["case_version"], source_ref=detail["source_ref"],
                                guidance=ignored_rules[test_type]))
            continue
        mapping = type_rules.get(test_type)
        if not isinstance(mapping, dict) or not _text(mapping.get("method")):
            problems.append("关联 Test %s 的 Test Type 为 %s，当前不支持；请用户调整 Test Type 或验收方案后重新读取 Jira。" %
                            (key, test_type))
            continue
        managed.append(dict(candidates[key], test_type=test_type,
                            case_version=detail["case_version"], source_ref=detail["source_ref"],
                            method=mapping["method"], guidance=mapping.get("guidance", ""),
                            jira_status=detail.get("status"), updated=detail.get("updated"),
                            status_rule=mapping if mapping.get("accepted_statuses") else None))
    if not managed:
        suffix = "；已忽略 %s" % "、".join(item["key"] for item in ignored) if ignored else ""
        problems.append("没有可纳管的验收用例（项目类型：%s）%s；请用户调整 Jira 或验收方案后重新读取 Jira。" %
                        ("、".join(sorted(type_rules)) or "未配置", suffix))
    return problems, managed, ignored


def confirmation_problems(report, tests, rules=None):
    """每个受管 Jira Test 都要有同版本、同方式的验收证据及用户确认。"""
    problems = []
    checkpoint = acceptance_checkpoint(rules or {})
    for test in tests:
        key = str(test["key"]).upper()
        if test.get("status_rule"):
            assessment = status_assessment(test)
            if not assessment["passed"]:
                problems.extend(assessment["problems"])
            continue
        due = report.get("checkpoints", {}).get(checkpoint, {}).get("due", [])
        items = [item for item_id, item in report["items"].items()
                 if (item["plan"]["checkpoint"] == checkpoint or
                     item_id in due and item["plan"].get("timing") == "after_fix") and
                 str(item["plan"]["case_ref"]).upper() == key and
                 item["plan"]["case_version"] == test["case_version"] and
                 item["plan"]["method"] == test["method"]]
        if not items:
            problems.append("关联 Test %s 尚未以当前 Jira 用例版本和 Test Type 在 %s 建立检查项" % (key, checkpoint))
            continue
        if not any(item["decision_valid"] and
                   ((item.get("decision") or {}).get("decision") or {}).get("outcome") == "accept"
                   for item in items):
            problems.append("关联 Test %s 尚未由用户基于当前 SHA 的 PASS 证据确认测试成功" % key)
    return problems


def status_assessment(test):
    """单一项目配置谓词；不产生执行结果或人工 proof。"""
    rule = test.get("status_rule") or {}
    status = test.get("jira_status")
    problems = []
    if not isinstance(status, dict) or not _text(status.get("name")):
        problems.append("关联 Test %s 缺少可回读状态" % test["key"])
        status = {}
    if not _text(test.get("updated")):
        problems.append("关联 Test %s 缺少 updated" % test["key"])
    names = rule.get("accepted_statuses", []) + rule.get("status_aliases", [])
    matched = (str(status["id"]) in rule.get("accepted_status_ids", []) if status.get("id")
               else status.get("name") in names)
    if not matched:
        problems.append("关联 Test %s 状态未满足项目通过条件" % test["key"])
    return {"evidence_type": "jira_status", "key": test["key"], "passed": not problems,
            "status": status, "updated": test.get("updated"), "source_ref": test["source_ref"],
            "case_version": test["case_version"], "problems": problems}


def snapshot_assessment(snapshot, rules, ctx, *, received_at=None):
    if snapshot.get("run_id") != ctx["run_id"] or not _text(snapshot.get("source_ref")):
        raise ValueError("Jira 测试快照必须绑定当前 run 和来源")
    observed = snapshot.get("observed_at", "")
    try:
        stamp = datetime.fromisoformat(observed.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Jira 测试快照需要带时区 observed_at")
    if received_at is not None and stamp > received_at:
        raise ValueError("Jira 测试快照 observed_at 晚于接收时间")
    problems, tests, ignored = linked_tests(snapshot, ctx["issue_key"], rules, ctx.get("withdrawn_test_keys", ()))
    if problems:
        raise ValueError("；".join(problems))
    result = {"run_id": ctx["run_id"], "source_ref": snapshot["source_ref"], "observed_at": observed,
              "tests": {t["key"]: status_assessment(t) for t in tests if t.get("status_rule")},
              "revisions": {name: row.get("live_revision") for name, row in ctx["repositories"].items()}}
    if ctx.get("execution_evidence_version", 4) >= 4:
        boundaries = ctx.get("execution_scope_boundaries", {})
        scopes = {key: revision for key, revision in ctx.get("execution_scope_revisions", {}).items()
                  if key not in boundaries or readback_after(snapshot, ctx["run_id"], boundaries[key])}
        if scopes:
            result["scope_revisions"] = scopes
    return result


def item_assessment(plan, rules, ctx):
    mappings = (rules.get("tests_passed") or {}).get("test_types", {})
    applies = plan["checkpoint"] == acceptance_checkpoint(rules) and any(
        r.get("method") == plan["method"] and r.get("accepted_statuses") for r in mappings.values())
    if not applies:
        return None
    record = ctx.get("jira_assessment") or {}
    key = str(plan["case_ref"]).upper()
    value = record.get("tests", {}).get(key)
    fresh = (record.get("run_id") == ctx["run_id"] and
             record.get("revisions", {}).get(plan["repository"]) == ctx["repositories"][plan["repository"]].get("live_revision"))
    if ctx.get("execution_evidence_version", 4) >= 4:
        scope_revision = ctx.get("execution_scope_revisions", {}).get(plan["id"])
        if scope_revision is not None:
            fresh = fresh and record.get("scope_revisions", {}).get(plan["id"]) == scope_revision
    boundaries = ctx.get("jira_test_status_boundaries", {})
    if key in boundaries:
        fresh = fresh and readback_after(record, ctx["run_id"], boundaries[key])
    return dict(value or {"evidence_type": "jira_status", "passed": False, "problems": ["缺少关联 Jira 状态回读"]},
                passed=bool(value and value["passed"] and fresh), fresh=fresh)


def with_snapshot(ctx, snapshot, rules):
    if snapshot is None or not any(r.get("accepted_statuses") for r in
            (rules.get("tests_passed") or {}).get("test_types", {}).values()):
        return ctx
    _, tests, _ = linked_tests(snapshot, ctx["issue_key"], rules, ctx.get("withdrawn_test_keys", ()))
    if any(t.get("status_rule") for t in tests):
        return dict(ctx, jira_assessment=snapshot_assessment(snapshot, rules, ctx, received_at=datetime.now(timezone.utc)))
    # A new empty or changed link set must invalidate previously accepted status items.
    if ctx.get("jira_assessment"):
        return dict(ctx, jira_assessment={})
    return ctx

#!/usr/bin/env python3
"""准备和记录一次非阻断 Jira 状态同步；实际 Jira 读写由 Agent 原生工具执行。

每个 task/run/trigger 幂等准备。外部工具由 Agent 原生权限执行，不保证强制单次调用。
prepare 接受实时 Jira issue 与可用 transitions 快照，
返回 transition 意图或跳过原因；complete 导入成功回执或写后回读。任何结果都不改变本地任务阶段。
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
import json
import copy
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from workflow import jira_tests, project_rules, quality, task_store, sync_recovery  # noqa: E402


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def state_path(base, task):
    suffix = hashlib.sha256(task["run_id"].encode()).hexdigest()[:24]
    return task_store.task_directory(base, task["issue_key"]) / ("jira-status-%s.json" % suffix)


def load_state(base, task):
    path = state_path(base, task)
    if not path.is_file():
        return {"schema_version": 1, "issue_key": task["issue_key"], "run_id": task["run_id"], "attempts": {}}
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("schema_version") != 1 or document.get("issue_key") != task["issue_key"] or document.get("run_id") != task["run_id"] or not isinstance(document.get("attempts"), dict):
        raise ValueError("Jira 状态同步记录损坏或不属于当前 task/run")
    writes = document.get("field_writes", {})
    if not isinstance(writes, dict) or any(not isinstance(row, dict) or row.get("operation_id") != key
            or row.get("status") not in ("intent", "verified", "not_written")
            or not all(isinstance(row.get(name), dict) and row[name] for name in ("fields", "before", "digests"))
            or set(row["fields"]) != set(row["before"]) or set(row["fields"]) != set(row["digests"])
            for key, row in writes.items()):
        raise ValueError("字段写入意图损坏，保留原材料核实")
    return document


def save_state(base, task, state, recovery=None):
    with task_store.task_run_lock(base, task["issue_key"], ownership=recovery is None):
        current = task_store.check_expected_run(base, task["issue_key"], task["run_id"])
        if recovery is None:
            from workflow import station_takeover
            station_takeover.require_external(base, current)
        else:
            trigger, original = recovery
            sync_recovery.require_receipt(base, current)
            if trigger.startswith("field:"):
                key = trigger.split(":", 1)[1]
                if load_state(base, current).get("field_writes", {}).get(key) != original:
                    raise ValueError("原字段意图已变化，拒绝过期回执")
                sync_recovery.validate_update(original, state["field_writes"][key], {"status", "readback_ref"})
            else:
                if load_state(base, current)["attempts"].get(trigger) != original:
                    raise ValueError("原 Jira 意图已变化，拒绝过期回执")
                sync_recovery.validate_update(original, state["attempts"][trigger],
                    {"completed_at", "readback_ref", "readback_status", "outcome", "reason", "message", "guidance"})
        if task.get("_revision") != current["_revision"]:
            raise ValueError("工位 revision 已变化，拒绝过期 Jira 状态回执")
        task_store._write_json_atomic(state_path(base, task), state)


def pending_field_writes(base, task):
    """保留同一任务旧 run 的未知字段写入，不能由重置掩盖。"""
    result = []
    for path in sorted(task_store.task_directory(base, task["issue_key"]).glob("jira-status-*.json")):
        if not re.fullmatch(r"jira-status-[0-9a-f]{24}\.json", path.name):
            continue
        saved = json.loads(path.read_text(encoding="utf-8"))
        old_task = dict(task, run_id=saved["run_id"])
        if path != state_path(base, old_task):
            raise ValueError("Jira 状态文件名与 run 不匹配")
        for key, record in load_state(base, old_task).get("field_writes", {}).items():
            if record["status"] == "intent":
                result.append(dict(record, run_id=old_task["run_id"]))
    return result


def config(base, task):
    profile = project_rules.load_profile(station=base)
    result = profile.get("jira", {}).get("status_sync")
    if not isinstance(result, dict) or result.get("schema_version") != 1:
        raise ValueError("当前 Project 未配置 Jira 状态同步")
    routing = task.get("facts", {}).get("jira_routing")
    default_class = profile.get("jira", {}).get("routing", {}).get("default_task_class")
    if default_class and task["task_class"] == default_class:
        if not routing or routing["task_class"] != task["task_class"]:
            raise ValueError("通用流程缺少真实 Jira 类型绑定")
        override = result.get("by_issue_type_id", {}).get(routing["issue_type_id"])
        if override is None:
            return dict(result, attempts={}, field_mappings={})
        if (not isinstance(override, dict) or not isinstance(override.get("attempts"), dict)
                or override.get("issue_type_ids") != [routing["issue_type_id"]]):
            raise ValueError("通用状态映射必须绑定精确 Jira 类型 ID")
        for rule in override["attempts"].values():
            if (not isinstance(rule, dict) or not str(rule.get("transition_id", "")).isdigit()
                    or not rule.get("from") or not rule.get("to") or not rule.get("local_stages")):
                raise ValueError("通用状态映射须明确来源、目标状态、适用阶段和转换 ID")
        return {"schema_version": 1, "field_mappings": {}, **override}
    if task["task_class"] not in result.get("task_classes", []):
        # 可采集和人工交接不代表新增自动转换权限。
        from workflow import jira_collect
        jira_collect.config(base, task)
        return dict(result, attempts={}, field_mappings={})
    overrides = result.get("by_task_class", {})
    if not isinstance(overrides, dict):
        raise ValueError("Jira 状态同步 by_task_class 必须是对象")
    if task["task_class"] in overrides:
        override = overrides[task["task_class"]]
        if not isinstance(override, dict) or not isinstance(override.get("attempts"), dict):
            raise ValueError("Jira 任务类型状态同步配置无效")
        result = dict(result, **override)
    return result


def read_input(path):
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError("无法读取 Jira 快照：%s" % error) from error
    if not isinstance(document, dict) or not isinstance(document.get("source_ref"), str) or not document["source_ref"].strip():
        raise ValueError("Jira 快照必须包含可回查 source_ref")
    return document


def issue_from(snapshot, issue_key):
    issue = snapshot.get("issue")
    if not isinstance(issue, dict) or str(issue.get("key", "")).upper() != issue_key:
        raise ValueError("Jira 快照不是当前任务")
    fields = issue.get("fields")
    if not isinstance(fields, dict):
        raise ValueError("Jira 快照缺少 issue.fields")
    status = fields.get("status")
    if not isinstance(status, dict) or not isinstance(status.get("name"), str) or not status["name"]:
        raise ValueError("Jira 快照缺少当前状态")
    return issue, fields, status


def test_link_requirement(rules, fields):
    """Describe the configured Jira Tests Pass rule from observed issue fields."""
    from workflow import jira_collect
    policy = rules.get("attempts", {}).get("tests_passed", {}).get("test_link_requirement")
    if policy is None:
        return None
    issue_types = policy["issue_types"]
    links = fields.get("issuelinks")
    has_test = isinstance(links, list) and any(
        jira_tests.valid_test_key(jira_collect.get(link, direction + ".key"))
        and jira_collect.get(link, direction + ".fields.issuetype.name") in issue_types
        for link in links for direction in ("inwardIssue", "outwardIssue"))
    label = policy.get("label")
    labels = fields.get("labels")
    exception = policy.get("exception")
    if has_test:
        outcome, reason = "linked", "Jira 已回读关联 Test"
    elif label and (not isinstance(labels, list) or any(not isinstance(value, str) for value in labels)):
        outcome, reason = "unread", "Jira 尚未完整回读标签，无法核对 Tests Pass 的 Test 要求"
    elif label and label not in labels:
        outcome, reason = "not_required", "当前 Jira 标签不触发 Tests Pass 的 Test 要求"
    elif exception and approved_test_exception(fields, exception):
        outcome, reason = "approved_exception", "Jira 已回读符合项目条件的低风险例外"
    elif not isinstance(links, list):
        outcome, reason = "unread", "Jira 尚未完整回读已链接工作项，无法核对 Tests Pass 的 Test 要求"
    else:
        outcome, reason = "missing", policy["missing_reason"]
    return {"outcome": outcome, "reason": reason, "source_ref": policy["source_ref"]}


def approved_test_exception(fields, rule):
    from workflow import jira_collect
    priority = jira_collect.get(fields, "priority.name")
    if not priority or priority in rule["excluded_priorities"]:
        return False
    for key, value in rule["options"].items():
        observed, current = jira_collect.field_value(fields, key)
        if not observed or jira_collect.get(current, "value") != value:
            return False
    observed, details = jira_collect.field_value(fields, rule["details_field"])
    return observed and jira_collect.present(details)


def test_link_transition_problems(requirement):
    if requirement and requirement["outcome"] in ("missing", "unread"):
        return [requirement["reason"]]
    return []


def tests_passed_form_problems(rules, snapshot):
    rule = rules.get("attempts", {}).get("tests_passed")
    if not rule:
        return []
    form = transition_for(snapshot, rule) or {}
    return ["Jira Tests Pass 缺少必填字段 %s" % item["name"] for item in
            missing_fields(snapshot["issue"]["fields"], form, rule.get("native_required_fields", {}))]


def decision_checkpoint(trigger, rule):
    if trigger == "takeover":
        return "intake"
    return "pr_review" if rule.get("require_delivery") else "acceptance"


def transition_decision_fields(transition, rule, rules):
    fields = set((transition or {}).get("fields") or {})
    for logical in rule.get("field_requirements", []):
        fields.update(rules.get("field_mappings", {}).get(logical, {}).get("aliases", [logical]))
    return fields


def transition_snapshot(snapshot, transition):
    metadata = snapshot.get("field_metadata", {})
    form = (transition or {}).get("fields") or {}
    if isinstance(metadata, dict) and isinstance(form, dict):
        metadata = {key: value for key, value in metadata.items() if key not in form}
    return dict(snapshot, transitions=[transition] if transition else [], field_metadata=metadata)


def scoped_decision_fields(packet, transition, rule, rules):
    fields = transition_decision_fields(transition, rule, rules)
    required = set(rule.get("field_requirements", []))
    fields.update(key for key, row in packet["fields"].items() if required.intersection(row["logical_keys"]))
    return fields


def intake_check(base, issue_key, snapshot):
    """Read the current Jira state and due fields before preparing any takeover write."""
    from workflow import issue_routing, jira_collect
    profile = project_rules.load_profile(station=base)
    routing = issue_routing.resolve(profile, issue_key, snapshot)
    _, fields, status = issue_from(snapshot, issue_key)
    task = task_store.read_task(base, issue_key)
    if task is None:
        task = {"issue_key": issue_key, "run_id": None, "task_class": routing["task_class"],
                "facts": {"jira_routing": routing}}
    else:
        binding = issue_routing.check_task(profile, task, fields)
        if binding and binding["issue_id"] != routing["issue_id"]:
            raise ValueError("Jira 接管快照的工作项 ID 与当前 run 不符")
    rules = config(base, task)
    forms = snapshot if isinstance(snapshot.get("transitions"), list) else {"transitions": []}
    applicable = [(key, rule, transition_for(forms, rule)) for key, rule in rules.get("attempts", {}).items()
                  if status_matches(rule, status["name"], "from")]
    transitions = {str(row["id"]): row for _, _, row in applicable if row}
    # Other available moves can use different fields (e.g. cancellation); they are
    # not intake prerequisites for the mapped action.
    targeted = dict(snapshot, transitions=list(transitions.values())) if forms is snapshot else snapshot
    checkpoint = max((decision_checkpoint(key, rule) for key, rule, _ in applicable),
                     key=jira_collect.CHECKPOINTS.index, default="intake")
    packet = jira_collect.collect(base, task, checkpoint, targeted)
    return {
        "issue_key": issue_key, "run_id": task["run_id"], "task_class": routing["task_class"],
        "current_status": status["name"], "source_ref": snapshot["source_ref"],
        "current_actions": [{"trigger": key, "transition_id": str(row["id"]) if row else None,
                             "form_observed": bool(row and isinstance(row.get("fields"), dict)),
                             "pending_fields": sorted(transition_decision_fields(row, rule, rules)
                                                      & set(packet["pending"]))}
                            for key, rule, row in applicable],
        "fields": {key: {"required": row["required"], "collect_at": row["collect_at"],
                         "logical_keys": row["logical_keys"], "metadata_verified": row["metadata_verified"],
                         "state": "unread" if not row["current_jira_observed"] else
                                  "present" if jira_collect.present(row["current_jira_value"]) else "empty"}
                   for key, row in packet["fields"].items()},
        "pending": packet["pending"], "confirmed": packet["confirmed"], "unknown": packet["unknown"],
        "tests_passed_test_requirement": test_link_requirement(rules, fields),
    }


def strict_checkpoint_ready(base, task, checkpoint, snapshot=None):
    rules = quality.config(base, task)
    if not quality.enabled(task, rules):
        return False, ["当前任务未启用质量检查"]
    report = quality.report(quality.load(base, task), rules, jira_tests.with_snapshot(quality.context(base, task), snapshot, rules), base=base, task=task)
    view = report["checkpoints"].get(checkpoint)
    if not view or not view["reviewed"]:
        return False, ["质量检查点 %s 尚未有效确认" % checkpoint]
    if quality.checkpoint_outcome(view) not in ("accept", "not_applicable"):
        return False, ["质量检查点 %s 不是通过或明确不适用" % checkpoint]
    problems = []
    for key in view["due"]:
        item = report["items"][key]
        item_decision = (item.get("decision") or {}).get("decision", {})
        if not quality.item_accepted(item, ("accept", "not_applicable")):
            problems.append("检查项 %s 未通过或未明确不适用" % key)
    return not problems, problems


def tests_passed_ready(base, task, snapshot):
    """按项目验收检查点核对 Jira 事实，不创建或编辑 Jira Test。"""
    quality_rules = quality.config(base, task)
    checkpoint_id = jira_tests.acceptance_checkpoint(quality_rules or {})
    ready, problems = strict_checkpoint_ready(base, task, checkpoint_id, snapshot)
    if not ready:
        return False, "quality_not_verified", problems, []
    report = quality.report(quality.load(base, task), quality_rules, jira_tests.with_snapshot(quality.context(base, task), snapshot, quality_rules), base=base, task=task)
    checkpoint = report["checkpoints"][checkpoint_id]
    outcome = quality.checkpoint_outcome(checkpoint)
    if outcome != "accept":
        return False, "quality_not_verified", ["%s 关联用例验收必须由用户确认通过，不能以不适用或风险处置进入 Tests Passed" % checkpoint_id], []
    status_rules = config(base, task)
    problems, tests, ignored = jira_tests.acceptance_tests(base, task, snapshot, quality_rules)
    problems.extend(jira_tests.confirmation_problems(report, tests, quality_rules))
    problems.extend(test_link_transition_problems(test_link_requirement(status_rules, snapshot["issue"]["fields"])))
    if problems:
        return False, "linked_test_facts_not_ready", problems, ignored
    if form_problems := tests_passed_form_problems(status_rules, snapshot):
        return False, "required_fields_missing", form_problems, ignored
    return True, "", [], ignored


def transition_for(snapshot, rule):
    transitions = snapshot.get("transitions")
    if not isinstance(transitions, list):
        return None
    configured_id = str(rule.get("transition_id") or "")
    for transition in transitions:
        if not isinstance(transition, dict):
            continue
        if transition.get("isAvailable") is False:
            continue
        target = transition.get("to") or {}
        if configured_id and str(transition.get("id") or "") != configured_id:
            continue
        if not status_matches(rule, target.get("name"), "to"):
            continue
        return transition
    return None


def pr_read_request(base, task, forms):
    """从真实提审表单和项目规则导出 issue 查询字段；本动作只读。"""
    from workflow import jira_collect
    if not isinstance(forms, dict):
        raise ValueError("转换响应必须是包含 transitions 的原生对象")
    rule = config(base, task).get("attempts", {}).get("pr_submitted")
    if not rule:
        raise ValueError("此任务类型没有配置提审转换")
    target = transition_for(forms, rule)
    fields = {"project", "issuetype", "status", "assignee", "versions", "fixVersions", "issuelinks"}
    form_fields = target.get("fields") if target else None
    if isinstance(form_fields, dict):
        fields.update(form_fields)
    _, spec = jira_collect.config(base, task)
    required = rule.get("field_requirements", [])
    for logical, field in spec["fields"].items():
        key = field.get("jira_id")
        if key and (logical in required or field["collect_at"] == "pr_review" or key in fields):
            fields.add(key)
            condition = field["required_when"]
            if isinstance(condition, dict):
                fields.add(condition["field"])
            fields.update(path.split(".")[1] for path in field["depends_on"] if path.startswith("jira."))
    return {"issue_key": task["issue_key"], "fields": sorted(fields),
            "transition_id": rule["transition_id"], "form_observed": isinstance(form_fields, dict)}


def delivery_ready(base, task, trigger, snapshot):
    """交付状态沿用真实 PR/完成检查，不以 Jira 状态或检查点名称代替合并。"""
    from workflow import repair_delivery, station, pr_ready
    try:
        completion = station.evaluate_completion(base, task)
        if completion["ready"] and completion["proof"]["deliveries"]:
            if trigger == "merged":
                problems = repair_delivery.close_problems(base, task, completion["proof"], snapshot.get("issue", {}))
                return not problems, problems
            problems = repair_delivery.impact_problems(base, task, snapshot.get("issue", {}))
            return not problems, problems
        if trigger == "merged":
            return False, completion["problems"] or ["当前任务没有已核验合并的代码交付"]
        result = pr_ready.check_snapshot(base, task["issue_key"], snapshot)
        problems = [p for check in result["checks"].values() for p in check["problems"]]
        problems += [p for row in result["remaining"] for p in row["problems"]]
        return bool(result["ready"] and result["pr_required"]), problems or (["当前任务无需 PR，不自动流转代码交付状态"] if not result["pr_required"] else [])
    except (ValueError, OSError, KeyError) as error:
        return False, ["交付事实尚不能核验：%s" % error]


def observed_attempts(base, task):
    """Project both state-transition journals without rewriting the original attempts."""
    from workflow import jira_backfill
    attempts = load_state(base, task)['attempts']
    recorded = attempts.get('merged', {})
    if recorded.get('outcome') in ('ready', 'unknown', 'failed', 'satisfied', 'succeeded'):
        return attempts
    receipt = jira_backfill.verified_merge_for_run(base, task)
    if receipt is None:
        return attempts
    target = config(base, task).get('attempts', {}).get('merged', {}).get('to')
    if not target:
        return attempts
    return dict(attempts, merged={'outcome': 'succeeded', 'readback_status': target,
                                  'source_ref': receipt['readback_ref'], 'operation_id': receipt['operation_id']})


def verified_original_pr(base, task, fields):
    """A single verified PR URL is a delivery fact, not a new decision."""
    from workflow import pr_ready
    candidates = {key for key, row in fields.items() if row["valid_value"]
                  and row["current_jira_observed"] and "original_pr_url" in row["logical_keys"]}
    if not candidates:
        return {}
    packet = pr_ready.submission_input(base, task)
    if len(packet["pull_requests"]) != 1:
        return {}
    observed = packet["pull_requests"][0]
    repositories = [row for row in task["repositories"] if row.get("pull_request")]
    if len(repositories) != 1 or repositories[0]["repository"] != observed["repository"]:
        return {}
    rows = pr_ready.submission_status(dict(task, repositories=repositories), packet)
    if not rows or not rows[0]["confirmed"]:
        return {}
    return {key: observed["source_ref"] for key in candidates if fields[key]["current_jira_value"] == observed["url"]}


def status_matches(rule, status, direction):
    configured = rule.get(direction, [])
    names = set(configured if isinstance(configured, list) else [configured])
    names.update(rule.get(direction + "_aliases", []))
    return status in names


def missing_fields(fields, transition, configured=None):
    from workflow import jira_collect
    required = dict(configured or {})
    screen_fields = transition.get("fields") or {}
    if isinstance(screen_fields, dict):
        required.update({key: metadata.get("name") or key for key, metadata in screen_fields.items()
                         if isinstance(metadata, dict) and metadata.get("required") is True})
    return [{"field": key, "name": name} for key, name in sorted(required.items())
            if not jira_collect.present(jira_collect.field_value(fields, key)[1])]


def local_source_available(task, source):
    value = task
    for part in source.split("."):
        if not isinstance(value, dict) or part not in value:
            return False
        value = value[part]
    return value not in (None, "", [], {})


def field_mapping(field, name, rules):
    for logical, mapping in rules.get("field_mappings", {}).items():
        if field == logical or field in mapping.get("aliases", []) or name in mapping.get("aliases", []):
            return logical, mapping
    return field, {}


def guidance_for(fields, rules, task):
    from workflow import repair_delivery
    configured = rules.get("field_guidance", {})
    result = []
    for item in fields:
        field = item["field"] if isinstance(item, dict) else item
        name = item.get("name", field) if isinstance(item, dict) else field
        logical, mapping = field_mapping(field, name, rules)
        sources = mapping.get("local_sources", [])
        entry = {
            "field": field,
            "name": name,
            "mapping": logical,
            "collect_at": mapping.get("collect_at", "执行 Jira 转换前"),
            "local_sources": sources,
            "available_local_sources": [source for source in sources if local_source_available(task, source)],
            "auto_fill": mapping.get("auto_fill", False),
            "guidance": mapping.get("guidance") or configured.get(
                field, "在 Jira 转换面板补齐该必填字段并回读；没有可信来源时跳过状态流转。"),
        }
        if field == "fixVersions" and repair_delivery.enabled(task):
            entry.update(collect_at="对应版本分支验收并合并后", auto_fill=False,
                         guidance="目标版本先写评论。线上提前必填时保留转换待办，请 Jira 管理方核实校验时机。")
        result.append(entry)
    return result


@sync_recovery.locked
def prepare(base, issue_key, trigger, snapshot, operation_id=None):
    from workflow import jira_backfill, repair_delivery
    jira_backfill.require_no_pending(base)
    task = task_store.read_task(base, issue_key)
    from workflow import station_takeover, quality, external_sync
    if trigger == 'takeover':
        station_takeover.require_external(base, task)
        if station_takeover.preparing(base, task):
            publications = quality.replay(quality.load(base, task))['publications']
            key = external_sync.takeover_publication_id(base, task, publications)
            if publications.get(key, {}).get('status') not in ('created', 'unknown', 'verified', 'deferred'):
                raise ValueError('先发布并回读接管评论或记录其未知结果，紧接着处理状态同步')
            from workflow import jira_watermark, jira_ownership
            jira_watermark.complete(base, issue_key, 'unknown', snapshot)
            jira_ownership.require(base, issue_key)
    else:
        task_store.require_development(base, task)
    rules = config(base, task)
    from workflow import issue_routing
    issue_routing.check_task(project_rules.load_profile(station=base), task,
                             snapshot.get("issue", {}).get("fields", {}))
    rule = rules.get("attempts", {}).get(trigger)
    if not isinstance(rule, dict):
        if task.get("facts", {}).get("jira_routing") and not trigger.startswith("native:"):
            return {"trigger": trigger, "outcome": "skipped", "reason": "transition_not_mapped",
                    "guidance": [{"guidance": "当前类型未映射此状态转换；评论上报实际进展，继续无依赖工作。"}]}
        if not trigger.startswith("native:"):
            raise ValueError("未知 Jira 状态同步节点：%s" % trigger)
        transition = next((t for t in snapshot.get("transitions", []) if "native:" + str(t.get("id")) == trigger), None)
        if not transition:
            raise ValueError("未回读当前原生转换，不能猜测 ID")
        from workflow import jira_collect
        packet = jira_collect.collect(base, task, "transition", snapshot)
        return {"trigger": trigger, "outcome": "handoff", "reason": "human_only_transition", "decision_packet": packet,
                "transition_id": str(transition["id"]), "guidance": [{"guidance": "本转换未获自动执行授权，完成本节点统一决策后交研发处理。"}]}
    if operation_id is not None and not re.fullmatch(r"op-[a-z0-9-]{8,80}", operation_id):
        raise ValueError("Jira operation_id 必须为稳定 op- 编号")
    issue, fields, status = issue_from(snapshot, issue_key)
    allowed_types = rules.get("issue_type_ids")
    if allowed_types is not None and str((fields.get("issuetype") or {}).get("id", "")) not in allowed_types:
        raise ValueError("Jira 工作类型与当前任务状态同步配置不匹配")
    state = load_state(base, task)
    previous = state["attempts"].get(trigger)
    if operation_id is not None:
        known = next((v for v in state.get("attempts_by_id", {}).values() if v.get("operation_id") == operation_id), None)
        if known and known.get("trigger") != trigger:
            raise ValueError("operation_id 不能复用于另一转换")
        if known and known.get("operation_id") != (previous or {}).get("operation_id"):
            return dict(known, repeated=True)
    retry_history = []
    request = None
    if operation_id is not None:
        prior_operation = previous and previous.get("operation_id")
        # 不以状态尚未改变或一次超时推断未写入；不同意图先消解前次结果。
        if previous and prior_operation != operation_id and previous.get("outcome") in ("ready", "unknown", "failed"):
            raise ValueError("前次 Jira 写入结果未确认，先回读原 operation，禁止换编号重发")
        field_keys = set()
        transition = transition_for(snapshot, rule)
        if transition:
            field_keys.update(transition.get("fields", {}))
        for logical in rule.get("field_requirements", []):
            field_keys.update(rules.get("field_mappings", {}).get(logical, {}).get("aliases", [logical]))
        from workflow import jira_collect
        inputs = {}
        for key in sorted(field_keys):
            observed, value = jira_collect.field_value(fields, key)
            if observed:
                inputs[key] = value
        request = {"run_id": task["run_id"], "trigger": trigger, "operation_id": operation_id,
                   "expected_from": previous["from_status"] if previous and prior_operation == operation_id else status["name"],
                   "inputs": inputs,
                   "form_digest": quality.digest((transition or {}).get("fields", {})),
                   "rule_digest": quality.digest(rule),
                   "decisions": {key: value["digest"] for key, value in state.get("decisions", {}).items() if key in field_keys}}
        if trigger == "tests_passed" and rule.get("test_link_requirement"):
            request["jira_test_requirement"] = test_link_requirement(rules, fields)["outcome"]
        if previous and prior_operation == operation_id and previous.get("outcome") != "skipped" and previous.get("request_digest") != quality.digest(request):
            # 到达目标后的回读不重建转换字段，原意图保持可恢复。
            if status["name"] not in previous.get("target_statuses", []):
                raise ValueError("同一 Jira operation 的确认输入已变化，请先回读原意图结果")
        if previous and prior_operation != operation_id:
            previous = None
    if previous:
        retryable = (previous.get("outcome") == "skipped" and
                     previous.get("reason") in ("quality_not_verified", "linked_test_facts_not_ready",
                                                "required_fields_missing", "transition_unavailable",
                                                "local_stage_mismatch", "jira_status_mismatch", "assignee_mismatch", "decision_inputs_pending", "delivery_not_verified"))
        if not retryable:
            return dict(previous, repeated=True)
        retry_history = list(previous.get("preflight_history", [])) + [{
            "at": previous.get("at"), "outcome": previous.get("outcome"),
            "reason": previous.get("reason"), "source_ref": previous.get("source_ref"),
        }]
    issue, fields, status = issue_from(snapshot, issue_key)
    record = {"trigger": trigger, "at": now(), "source_ref": snapshot["source_ref"],
              "from_status": status["name"], "target_status": rule["to"],
              "target_statuses": sorted({rule["to"], *rule.get("to_aliases", [])})}
    if retry_history:
        record["preflight_history"] = retry_history
    if operation_id is not None:
        record.update(operation_id=operation_id, request=request, request_digest=quality.digest(request),
                      attempt_id=quality.digest(request))
    record["field_plan"] = guidance_for(rule.get("field_requirements", []), rules, task)
    if task["stage"] not in rule.get("local_stages", []):
        record.update(outcome="skipped", reason="local_stage_mismatch",
                      guidance=[{"guidance": "当前本地阶段为 %s，本节点只允许在 %s 尝试。" %
                                             (task["stage"], "、".join(rule.get("local_stages", [])))}])
    elif rule.get("require_delivery"):
        ready, problems = delivery_ready(base, task, trigger, snapshot)
        if not ready:
            record.update(outcome="skipped", reason="delivery_not_verified",
                          guidance=[{"guidance": problem} for problem in problems])
        elif status_matches(rule, status["name"], "to"):
            record.update(outcome="satisfied", reason="target_already_reached", guidance=[])
        elif not status_matches(rule, status["name"], "from"):
            record.update(outcome="skipped", reason="jira_status_mismatch",
                          guidance=[{"guidance": "按实时 Jira 状态顺序补齐前置节点，不跳过验收、审批或使用无代码转换。"}])
        else:
            record = prepare_transition(record, snapshot, fields, rule, rules, task)
    elif trigger == "tests_passed":
        ready, reason, problems, ignored = tests_passed_ready(base, task, snapshot)
        ignored_view = [{"key": test["key"], "test_type": test["test_type"],
                         "guidance": test["guidance"]} for test in ignored]
        if not ready:
            record.update(outcome="skipped", reason=reason, ignored_tests=ignored_view,
                          guidance=[{"guidance": problem} for problem in problems])
        elif (status_matches(rule, status["name"], "to")
                or repair_delivery.previous_line(task) and status_matches(
                    rules.get("attempts", {}).get("pr_submitted", {}), status["name"], "to")):
            record.update(outcome="satisfied", reason="target_already_reached",
                          ignored_tests=ignored_view, guidance=[])
        elif not status_matches(rule, status["name"], "from"):
            record.update(outcome="skipped", reason="jira_status_mismatch", ignored_tests=ignored_view,
                          guidance=[{"guidance": "Jira 当前状态为 %s，不能由本节点自动流转到 %s；PR Ready 时人工处理。" %
                                                     (status["name"], rule["to"])}])
        else:
            record = prepare_transition(record, snapshot, fields, rule, rules, task)
            record["ignored_tests"] = ignored_view
    elif status_matches(rule, status["name"], "to"):
        record.update(outcome="satisfied", reason="target_already_reached", guidance=[])
    elif not status_matches(rule, status["name"], "from"):
        record.update(outcome="skipped", reason="jira_status_mismatch",
                      guidance=[{"guidance": "Jira 当前状态为 %s，不能由本节点自动流转到 %s；PR Ready 时人工处理。" %
                                             (status["name"], rule["to"])}])
    elif rule.get("require_current_assignee"):
        assignee = fields.get("assignee") or {}
        current_user = snapshot.get("current_user") or {}
        if not assignee.get("accountId") or assignee.get("accountId") != current_user.get("accountId"):
            record.update(outcome="skipped", reason="assignee_mismatch",
                          guidance=guidance_for(["assignee"], rules, task))
        else:
            record = prepare_transition(record, snapshot, fields, rule, rules, task)
    elif rule.get("require_quality_checkpoint"):
        ready, problems = strict_checkpoint_ready(base, task, rule["require_quality_checkpoint"])
        if not ready:
            record.update(outcome="skipped", reason="quality_not_verified",
                          guidance=[{"guidance": problem} for problem in problems])
        else:
            record = prepare_transition(record, snapshot, fields, rule, rules, task)
    else:
        record = prepare_transition(record, snapshot, fields, rule, rules, task)
    if operation_id is not None:
        from workflow import jira_collect
        checkpoint = decision_checkpoint(trigger, rule)
        transition = transition_for(snapshot, rule)
        targeted = transition_snapshot(snapshot, transition)
        packet = jira_collect.collect(base, task, checkpoint, targeted)
        record["decision_packet"] = packet
        blocking_fields = scoped_decision_fields(packet, transition, rule, rules)
        record["blocking_fields"] = sorted(blocking_fields)
        reuse = (verified_original_pr(base, task, packet["fields"])
                 if trigger == "pr_submitted" and record["outcome"] == "ready" else {})
        if reuse:
            record["reused_facts"] = reuse
        pending = (set(packet["pending"]) & blocking_fields) - reuse.keys()
        record["blocking_pending"] = sorted(pending)
        unknown = [row for row in packet["unknown"] if row.get("due")
                   and (not row.get("field") or row["field"] in blocking_fields)]
        # 只阻塞本次外部转换，不阻塞本地研发。
        if record["outcome"] == "ready" and (pending or unknown):
            record.update(outcome="skipped", reason="decision_inputs_pending")
        state.setdefault("attempts_by_id", {})[record["attempt_id"]] = copy.deepcopy(record)
    state["attempts"][trigger] = record
    save_state(base, task, state)
    return record


def prepare_transition(record, snapshot, fields, rule, rules, task):
    transition = transition_for(snapshot, rule)
    if transition is None:
        record.update(outcome="skipped", reason="transition_unavailable",
                      guidance=[{"guidance": "Jira 未返回到 %s 的可用转换；核对当前状态、Workflow 和权限。" % rule["to"]}])
        return record
    if not isinstance(transition.get("fields"), dict):
        record.update(outcome="skipped", reason="transition_unavailable",
                      guidance=[{"guidance": "转换表单未完整回读，请读取 transitions.fields"}])
        return record
    missing = missing_fields(fields, transition)
    if missing:
        record.update(outcome="skipped", reason="required_fields_missing",
                      missing_fields=[item["field"] for item in missing],
                      guidance=guidance_for(missing, rules, task))
        return record
    record.update(outcome="ready", reason="transition_prepared", transition_id=str(transition["id"]),
                  transition_name=transition.get("name") or rule.get("transition_name"), guidance=[])
    return record


@sync_recovery.local_locked
def complete(base, issue_key, trigger, outcome, snapshot, message, operation_id=None):
    if outcome not in ("failed", "unknown", "not_written", "succeeded"):
        raise ValueError("无效 Jira 回执结果")
    task = task_store.read_task(base, issue_key)
    state = load_state(base, task)
    record = state["attempts"].get(trigger)
    if not record or record.get("outcome") not in ("ready", "unknown", "failed", "succeeded"):
        raise ValueError("本节点没有待完成的 Jira 状态转换意图")
    sync_recovery.require_receipt(base, task)
    original = copy.deepcopy(record)
    if operation_id is not None and record.get("operation_id") != operation_id:
        raise ValueError("Jira 回执不是原 operation")
    if outcome == "succeeded":
        from workflow import jira_collect
        if not operation_id or not record.get("transition_id"):
            raise ValueError("转换成功回执需要原操作及转换 ID")
        request = {"transition": {"id": record["transition_id"]}}
        observed_status = None
        if snapshot.get("tool") == "transitionJiraIssue":
            source_ref = sync_recovery.jira_response_source(base, operation_id, request, snapshot)
            response = snapshot.get("response", {}).get("data", {})
            observed_status = response.get("statusName")
            if ("error" in response or str(response.get("transitionId")) != record["transition_id"]
                    or response.get("message") != "Issue %s transitioned successfully" % issue_key
                    or observed_status not in record.get("target_statuses", [record["target_status"]])):
                raise ValueError("MCP 回执不能证明原 Jira 转换已完成")
        else:
            source_ref = sync_recovery.jira_rest_completion(
                base, operation_id, request, snapshot,
                method="POST", path="/rest/api/3/issue/" + issue_key + "/transitions")
        jira_collect.require_safe(project_rules.load_admission(station=base), source_ref, "Jira 转换回执")
        if record.get("outcome") == "succeeded":
            if record.get("reason") == "native_write_completed" and record.get("readback_ref") == source_ref:
                return record
            raise ValueError("转换已有不同结论，拒绝替换原回执")
        record.update(completed_at=now(), readback_ref=source_ref, outcome="succeeded",
                      reason="native_write_completed", guidance=[])
        if observed_status:
            record["readback_status"] = observed_status
        if record.get("attempt_id"):
            state.setdefault("attempts_by_id", {})[record["attempt_id"]] = copy.deepcopy(record)
        save_state(base, task, state, recovery=(trigger, original))
        return record
    if record.get("outcome") == "succeeded":
        raise ValueError("转换已结清，不能替换原回执")
    if outcome == "not_written":
        evidence = snapshot.get("operation_result", {})
        if (not operation_id or evidence.get("operation_id") != operation_id or evidence.get("effect") != "not_written"
                or not evidence.get("source_ref")):
            raise ValueError("确认未写入需要原操作明确结果来源，当前状态不等于目标不能证明未写入")
    from workflow import jira_collect

    _, fields, status = issue_from(snapshot, issue_key)
    reached = status["name"] in record.get("target_statuses", [record["target_status"]])
    missing = []
    if reached:
        metadata = snapshot.get("field_metadata", {})
        for field, expected in record.get("request", {}).get("inputs", {}).items():
            present, actual = jira_collect.field_value(fields, field)
            decision = state.get("decisions", {}).get(field, {})
            schema = metadata.get(field, decision.get("metadata", {})).get("schema", {})
            if not present or not jira_collect.field_matches(
                    expected, actual, schema, field, snapshot.get("body_representation")):
                missing.append(field)
    record["completed_at"] = now()
    record["readback_ref"] = snapshot["source_ref"]
    record["readback_status"] = status["name"]
    record["outcome"] = "satisfied" if reached and not missing and outcome != "not_written" else outcome
    record["reason"] = ("target_read_back_fields_unverified" if missing else "target_read_back"
                        if record["outcome"] == "satisfied" else "transition_%s" % outcome)
    if message:
        text = str(message)[:600]
        admission = project_rules.load_admission(station=base)
        record["message"] = ("外部错误信息含敏感内容，原文未保存" if project_rules.scan_sensitive(admission, text)
                             else text)
    if missing:
        record["guidance"] = [{"field": field, "guidance": "目标状态已达到，原转换字段缺失或不匹配，先补查原值。"}
                              for field in missing]
    elif record["outcome"] == "satisfied":
        record["guidance"] = []
    else:
        record["guidance"] = [{"guidance": "自动状态转换未确认成功；本地流程继续，PR Ready 时根据 Jira 原始提示人工处理。"}]
    if record.get("attempt_id"):
        state.setdefault("attempts_by_id", {})[record["attempt_id"]] = copy.deepcopy(record)
    save_state(base, task, state, recovery=(trigger, original))
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--brief", action="store_true", help="只展开本次转换的结果与缺项；完整决定仍在原操作中")
    p.add_argument("--expected-run-id", required=True)
    p.add_argument("--issue-key", required=True)
    p.add_argument("--trigger", required=True)
    p.add_argument("--operation-id", required=True)
    p.add_argument("--input", required=True)
    p.add_argument("--dir", default=".")
    p = sub.add_parser("complete")
    p.add_argument("--expected-run-id", required=True)
    p.add_argument("--issue-key", required=True)
    p.add_argument("--trigger", required=True)
    p.add_argument("--operation-id", required=True)
    p.add_argument("--outcome", choices=("failed", "unknown", "not_written", "succeeded"), required=True)
    p.add_argument("--input", required=True)
    p.add_argument("--message", default="")
    p.add_argument("--dir", default=".")
    p = sub.add_parser("status")
    p.add_argument("--issue-key", required=True)
    p.add_argument("--dir", default=".")
    p = sub.add_parser("intake-check", help="接管前只读核对 Jira 状态、当前表单和 Test 要求")
    p.add_argument("--issue-key", required=True)
    p.add_argument("--input", required=True)
    p.add_argument("--dir", default=".")
    for name in ("collect", "confirm", "prepare_fields", "readback_fields"):
        p = sub.add_parser(name)
        p.add_argument("--issue-key", required=True)
        p.add_argument("--expected-run-id", required=True)
        p.add_argument("--checkpoint", choices=("intake", "design_review", "acceptance", "pr_review", "transition"), required=True)
        p.add_argument("--input", required=True)
        p.add_argument("--dir", default=".")
    for name in ("backfill-plan", "backfill-prepare", "backfill-readback", "backfill-status",
                 "backfill-comment-prepare", "backfill-comment-readback",
                 "merged-plan", "merged-prepare", "merged-readback"):
        backfill = sub.add_parser(name)
        backfill.add_argument("--issue-key", required=True)
        backfill.add_argument("--input", required=name != "backfill-status")
        backfill.add_argument("--dir", default=".")
    p = sub.add_parser("pr-read-request", help="根据提审表单生成定向字段请求")
    p.add_argument("--issue-key", required=True)
    p.add_argument("--expected-run-id", required=True)
    p.add_argument("--input", help="含原生 transitions.fields 的 JSON 文件；省略时先取得目标转换 ID")
    p.add_argument("--dir", default=".")
    args = parser.parse_args()
    try:
        if args.command.startswith(("backfill-", "merged-")):
            from workflow import jira_backfill
            result = jira_backfill.command(args.dir, args.issue_key, args.command, args.input)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "intake-check":
            with task_store.task_state_lock(args.dir, execution=False):
                result = intake_check(args.dir, task_store.validate_issue_key(args.issue_key), read_input(args.input))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        task_store.station_project(args.dir)
        issue = task_store.resolve_issue(args.dir, args.issue_key)
        if args.command == "pr-read-request":
            task = task_store.read_task(args.dir, issue)
            if task["run_id"] != args.expected_run_id:
                raise ValueError("当前 run 与预期不符")
            result = pr_read_request(args.dir, task, json.loads(Path(args.input).read_text()) if args.input else {})
            print(json.dumps(result, ensure_ascii=False))
            return 0
        with task_store.task_run_lock(args.dir, issue, execution=args.command != "status", ownership=args.command not in ("complete", "readback_fields")):
            task = task_store.read_task(args.dir, issue)
            if args.command != "status":
                task_store.check_expected_run(args.dir, issue, args.expected_run_id)
                if args.command not in ("complete", "readback_fields"):
                    from workflow import station_takeover
                    if getattr(args, 'trigger', None) == 'takeover':
                        station_takeover.require_external(args.dir, task)
                    else:
                        task_store.require_development(args.dir, task)
            if args.command in ("collect", "confirm", "prepare_fields", "readback_fields"):
                from workflow import jira_collect
                document = json.loads(Path(args.input).read_text())
                snapshot = document["snapshot"] if args.command in ("collect", "confirm") else None
                proposals = document.get("proposals", {})
                if args.command == "prepare_fields":
                    result = jira_collect.prepare_fields(args.dir, task, args.checkpoint, document)
                elif args.command == "readback_fields":
                    result = jira_collect.readback_fields(args.dir, task, document)
                elif args.command == "collect":
                    result = jira_collect.collect(args.dir, task, args.checkpoint, snapshot, proposals, trigger=document.get("trigger"))
                else:
                    result = jira_collect.confirm(args.dir, issue, args.expected_run_id, args.checkpoint,
                        snapshot, proposals, document["field_digests"], document["proof"], trigger=document.get("trigger"))
            elif args.command == "prepare":
                result = prepare(args.dir, issue, args.trigger, read_input(args.input), args.operation_id)
                if args.brief and result.get("decision_packet"):
                    packet = result["decision_packet"]
                    result = {key: value for key, value in result.items() if key not in ("decision_packet", "request")}
                    result["decision_packet"] = {key: packet[key] for key in ("pending", "unknown", "source_ref")}
                    result["details"] = "jira_status.py status 按原 operation_id 读取完整记录，无需重发 prepare"
            elif args.command == "complete":
                result = complete(args.dir, issue, args.trigger, args.outcome, read_input(args.input), args.message, args.operation_id)
            else:
                result = load_state(args.dir, task)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, KeyError, TypeError, json.JSONDecodeError) as error:
        print("错误：%s" % error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

"""汇总同步待办并导入字段回读；不发送请求、不改变执行事实或阶段。"""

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
import subprocess
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from workflow import jira_status, jira_watermark, quality, repair_delivery, task_store


def state_path(base, task):
    return task_store.task_directory(base, task["issue_key"]) / ("jira-fields-%s.json" % quality.digest(task["run_id"])[:24])


def load(base, task):
    path = state_path(base, task)
    if not path.exists():
        return {}
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("run_id") != task["run_id"] or document.get("issue_key") != task["issue_key"] or not isinstance(document.get("fields"), dict):
        raise ValueError("字段同步记录不属于当前 task/run 或已损坏")
    return document["fields"]


def record_readback(base, task, payload):
    quality.quality_contract.validate(payload, "jira-field-readback.schema.json")
    key = payload["fact_key"]
    value = task.get("facts", {}).get(key)
    if value is None or payload.get("expected_fact_digest") != quality.digest(value):
        raise ValueError("本地有效事实已变化或摘要不匹配，先重新核对")
    issue = payload.get("issue", {})
    if issue.get("key") != task["issue_key"] or not isinstance(payload.get("source_ref"), str) or not payload["source_ref"].strip():
        raise ValueError("字段回读必须绑定当前 Jira 任务与来源")
    actual = issue.get("fields", {}).get(payload["jira_field"])
    expected = value
    if key == "problem_version":
        plan = task["facts"]["issue_version_plan"]
        from workflow import issue_versions
        if payload["jira_field"] != issue_versions.rules(base, task)["field"]:
            raise ValueError("问题版本只能核对 Jira 影响版本字段")
        expected = sorted(v["name"] for v in plan["versions"])
        actual = sorted(v["name"] for v in actual) if isinstance(actual, list) and all(isinstance(v, dict) and isinstance(v.get("name"), str) for v in actual) else None
    if actual != expected:
        raise ValueError("Jira 字段与本地有效事实不一致，保留待办")
    record = {"status": "verified", "fact_digest": quality.digest(value), "jira_field": payload["jira_field"],
              "source_ref": payload["source_ref"]}
    return save_receipt(base, task, key, record)


def save_receipt(base, task, key, record):
    from workflow import project_rules
    if project_rules.scan_sensitive(project_rules.load_admission(station=base), json.dumps(record, ensure_ascii=False)):
        raise ValueError("回读来源含敏感内容，请脱敏")
    with task_store.task_run_lock(base, task["issue_key"]):
        current = task_store.check_expected_run(base, task["issue_key"], task["run_id"])
        task_store.require_development(base, current)
        if task.get("_revision") != current["_revision"]:
            raise ValueError("工位 revision 已变化，拒绝过期字段回读")
        if current.get("facts") != task.get("facts"):
            raise ValueError("本地事实已变化，拒绝过期回读")
        records = load(base, current)
        records[key] = record
        task_store._write_json_atomic(state_path(base, task), {"issue_key": task["issue_key"], "run_id": task["run_id"], "fields": records})
    return record


def existing_warnings(base, task):
    """只核验已登记外部意图/回读；清理不重新判断当前质量准入。"""
    result = []

    def add(kind, status, reason, reference="", run_id=None):
        result.append({"kind": kind, "status": status, "reason": reason,
                       "source_ref": reference, "run_id": run_id or task["run_id"],
                       "recovery": "任务已完成；仅核对原操作回执，无法关联原操作的缺项交研发处理，不新增发送" if task.get("stage") == "completed"
                       else "先回读定位原操作，禁止盲目重发" if status == "unknown"
                       else "下次阶段同步或 Jira 评论时说明；按已有授权补写并回读"})

    from workflow import jira_worklog
    worklogs = jira_worklog.all_pending(base)
    if worklogs:
        add('jira_worklog', 'unknown' if any(row['status'] == 'intent' for row in worklogs) else 'deferred',
            '工时有未结算、未计量或待登记工作段；保留原材料并按工时入口核实')
        result[-1]['worklogs'] = worklogs

    watermark = jira_watermark.status(base, task)
    if watermark["outcome"] != "verified":
        unresolved = (watermark["outcome"] in ("ready", "unknown", "failed") or
                      (watermark["outcome"] == "stale" and watermark.get("readback_value") != watermark.get("version")))
        add("agenticops_version", "unknown" if unresolved else "deferred",
            watermark.get("reason", "水印未同步"), watermark.get("source_ref", ""))
    for record in jira_status.pending_field_writes(base, task):
        add("jira_fields:" + record["operation_id"], "unknown", "字段写入尚未回读；保留原操作",
            record["source_ref"], record["run_id"])
    attempts = jira_status.observed_attempts(base, task)
    for node, record in attempts.items():
        if (not isinstance(record, dict) or record.get("outcome") not in
                ("ready", "unknown", "failed", "not_written", "skipped", "satisfied", "succeeded") or
                record.get("run_id", task["run_id"]) != task["run_id"] or
                record.get("issue_key", task["issue_key"]) != task["issue_key"]):
            raise ValueError("Jira 状态同步意图损坏或不属于当前 task/run")
        if record["outcome"] not in ("satisfied", "succeeded"):
            add("jira_status:" + node, "unknown" if record["outcome"] in ("ready", "unknown", "failed") else "deferred",
                record.get("reason", "状态尚未同步"), record.get("source_ref", ""))
    from workflow.quality_write import STATE_FILE
    for path in sorted(task_store.task_directory(base, task["issue_key"]).glob("quality-*.json")):
        if not STATE_FILE.fullmatch(path.name):
            continue
        state = json.loads(path.read_text(encoding="utf-8"))
        quality.quality_contract.validate(state, "quality-state.schema.json")
        old_task = dict(task, run_id=state["run_id"])
        if path != quality.state_path(base, old_task):
            raise ValueError("质量日志文件名与 run 不匹配")
        state = quality.load(base, old_task)
        for key, record in quality.replay(state)["publications"].items():
            if state["run_id"] != task["run_id"] and record["status"] not in ("intent", "unknown", "created"):
                continue
            if record["status"] not in ("verified", "delivered", "not_required"):
                add("comment:" + key, "unknown" if record["status"] in ("intent", "unknown", "created") else "deferred",
                    record.get("reason", "评论状态：" + record["status"]), record.get("source_ref", ""), state["run_id"])
    return result


def warnings(base, task, report=None):
    result = existing_warnings(base, task)
    if task.get("stage") == "completed":
        return result  # 终态只审计既有操作，不派生新的阶段同步义务。

    def add(kind, status, reason, reference=""):
        result.append({"kind": kind, "status": status, "reason": reason,
                       "source_ref": reference, "run_id": task["run_id"],
                       "recovery": "下次阶段同步或 Jira 评论时说明；按已有授权补写并回读"})

    from workflow import project_rules
    from workflow import jira_worklog
    reminder = jira_worklog.timing_reminder(base, task)
    if reminder:
        add('jira_worklog_timing', 'deferred', reminder)
        result[-1]['recovery'] = reminder
    watermark = jira_watermark.status(base, task)
    if watermark.get("outcome") == "verified" and watermark.get("marker_version") != 2 and jira_watermark.config(base).get("schema_version") == 2:
        add("agenticops_version", "deferred", "旧版水印已回读；prepare 补齐四项标记，不覆盖原在途意图")
    attempts = jira_status.observed_attempts(base, task)
    status_rules = jira_status.config(base, task)
    if status_rules.get("attempts"):
        due = ["takeover"]
        if task.get("stage") in ("ci_validation", "completed"):
            due.append("tests_passed")
            if attempts.get("tests_passed", {}).get("outcome") in ("satisfied", "succeeded"):
                due.append("pr_submitted")
            if (attempts.get("pr_submitted", {}).get("outcome") in ("satisfied", "succeeded")
                    and any(row.get("deliveries") for row in task.get("task_repositories", {}).values())):
                due.append("merged")
        for node in due:
            if node in status_rules["attempts"] and node not in attempts:
                add("jira_status:" + node, "deferred", "本节点尚无同步记录")
    plan = task.get("facts", {}).get("issue_version_plan", {})
    if repair_delivery.enabled(task):
        if (not task.get("archive_ref") and task.get("stage") in ("implementation", "pr_review", "ci_validation")
                and repair_delivery.impact_problems(base, task)):
            add("affected_versions", "deferred", "按有效方案授权回写并回读已证实的 Jira 影响版本；开 Draft PR 前复核最新范围",
                plan.get("source_ref", ""))
    elif (plan.get("sync_status") == "pending"
          and load(base, task).get("problem_version", {}).get("fact_digest")
          != quality.digest(task.get("facts", {}).get("problem_version"))):
        add("affected_versions", "deferred", "本地确认版本：%s；Jira 初始值：%s" % (
            "、".join(v["name"] for v in plan["versions"]),
            plan.get("observed", {}).get("issue", {}).get("fields", {}).get("versions")), plan.get("source_ref", ""))
    rules = quality.config(base, task)
    if not quality.enabled(task, rules):
        return result
    report = report or quality.report(quality.load(base, task), rules, quality.context(base, task), base=base, task=task)
    intake_id = takeover_publication_id(base, task, report.get("publications", {}))
    if (rules.get("publication_mode") in ("checkpoint", "collaboration") and jira_watermark.config(base).get("schema_version") == 2
            and task.get("source_prepared") and intake_id not in report.get("publications", {})):
        add("takeover_summary", "deferred", "接管待收尾：人读摘要尚未发起；先核验四项标记，再处理 takeover_comment")
    for checkpoint, view in report["checkpoints"].items():
        if view["reviewed"] and not view["published"] and not view.get("publication_resolved"):
            add("checkpoint:" + checkpoint, "deferred", "检查点已确认，当前评论尚未回读验证")
    return result


def takeover_sources(base, task):
    from workflow import station_operation
    current = task.get('engineering_baseline', {})
    if current.get('status') == 'frozen':
        return current.get('repositories', {})
    operation = station_operation.read(base) or {}
    value = operation.get('takeover_baseline') if operation.get('run_id') == task['run_id'] else None
    return (value or task.get('engineering_baseline', {})).get('repositories', {})


def takeover_publication_id(base, task, publications=None):
    from workflow import station_operation
    root = 'takeover-' + quality.digest([task['issue_key'], task['run_id']])[:20]
    operation = station_operation.read(base) or {}
    records = [(key, record) for key, record in (publications or {}).items()
               if is_takeover_publication(task, key)]
    for key, record in records:
        if record['status'] in ('intent', 'created', 'unknown'):
            return key  # 先回读未知旧发送，不用更正掩盖原意图。
    if not records:
        return root
    key, latest = records[-1]
    body = latest.get('body', '')
    sources = takeover_sources(base, task)
    explicit_change = operation.get('run_id') == task['run_id'] and operation.get('takeover_revisions')
    previous_sources = task.get('replan', {}).get('sources')
    explicit_change = explicit_change or (isinstance(previous_sources, dict) and set(previous_sources) != set(sources))
    if not body.startswith('AgenticOps 已接管') and not explicit_change:
        return key  # 旧已发模板不因升级补发。
    marker = jira_watermark.status(base, task)
    if not sources or marker.get('marker_version') != 2:
        return key
    expected = takeover_body(task, key, marker, sources)
    if takeover_source_lines(body) == takeover_source_lines(expected):
        return key
    # 引用上次发布身份，A→B→A→B 也各有替代说明；普通重试仍稳定。
    return root + '-sources-' + quality.digest([sources, key])[:20]


def takeover_source_lines(body):
    # 仅比较已保存评论的来源列表，避免模板排版升级产生重复评论；不用于写入回读验收。
    sources = body.partition('本次确认的源码来源：')[2].partition('以上为本次选定的源码来源')[0]
    return [line.strip().removeprefix('- ').removeprefix('* ') for line in sources.splitlines() if line.strip()]


def is_takeover_publication(task, key):
    import re
    root = 'takeover-' + quality.digest([task['issue_key'], task['run_id']])[:20]
    return isinstance(key, str) and bool(re.fullmatch(re.escape(root) + r'(?:-sources-[a-f0-9]{20})?', key))


def takeover_body(task, publication_id, watermark, repositories=None):
    """预检来源不等于源码已准备；旧已发布正文按原日志保留。"""
    lines = ['AgenticOps 已接管，开始处理本任务。',
             '操作人：' + watermark['actor']['displayName'], '', '本次确认的源码来源：']
    if '-sources-' in publication_id:
        lines.insert(1, '源码来源更正：以下列表替代本 run 先前接管评论中的来源信息。')
    repositories = repositories if repositories is not None else task.get('engineering_baseline', {}).get('repositories', {})
    if not repositories:
        raise ValueError('接管评论缺少完整已核验的源码来源')
    for name, repository in sorted(repositories.items()):
        kind, ref = repository.get('ref_kind'), repository.get('ref_name')
        if kind == 'branch' and ref:
            lines.append('%s：%s' % (name, ref))
        elif kind in ('tag', 'sha', 'commit'):
            lines.append('%s：无分支（%s：%s）' % (name, 'Tag' if kind == 'tag' else 'SHA', ref or repository.get('commit_sha', '')))
        else:
            raise ValueError('仓库缺少已核验来源分支或 Tag/SHA：' + name)
    lines.extend(['', '以上为本次选定的源码来源，源码准备尚未完成。'])
    return '\n\n'.join(line for line in lines if line)


def takeover_progress(base, task, publications, *, summary_required=True):
    """接管事务的只读投影；所有证据仍由原协调、水印和发布模块拥有。"""
    from workflow import jira_ownership
    try:
        jira_ownership.require(base, task["issue_key"])
        coordination = True
        reason = ""
    except ValueError as error:
        coordination, reason = False, str(error)
    marker = jira_watermark.status(base, task)
    rules = jira_watermark.config(base)
    marker_ready = (jira_watermark.summary_ready(base, task) if rules.get("schema_version") == 2
                    else marker.get("outcome") == "verified")
    publication_id = takeover_publication_id(base, task, publications)
    publication = publications.get(publication_id, {})
    source_ready = bool(task.get("source_prepared"))
    steps = {"markers": coordination and marker_ready, "summary": not summary_required or publication.get("status") == "verified", "source": source_ready}
    missing = [key for key, done in steps.items() if not done]
    field_ids = [rules["field_id"], *rules.get("marker_fields", {}).values()]
    marker_id = jira_watermark.operation_id(task)
    # ready 表示精确意图存在，不能证明请求尚未发送；中断后先回读。
    legacy_resolved = (rules.get("schema_version") == 2 and marker.get("marker_version") != 2
                       and (marker.get("outcome") == "verified" or
                            marker.get("readback_ref") and marker.get("readback_value") == marker.get("version")))
    marker_action = "prepare" if marker.get("outcome") == "missing" or legacy_resolved else "complete"
    next_step = missing[0] if missing else None
    progress = {"status": "complete" if not missing else "pending",
            "label": "接管完成（基于已有回读）" if not missing else "接管待收尾",
            "issue_key": task["issue_key"], "run_id": task["run_id"],
            "steps": steps, "remaining": missing, "next_step": next_step,
            "reason": reason or ("" if not missing else "缺少已核验的" + "、".join(missing)),
            "independent_read_only_allowed": True,
            "ownership_note": "四项标记不证明在线或全局互斥；工作段和关键写入前重新原生回读",
            "markers": {"operation_id": marker_id, "status": marker["outcome"],
                "write_started": "not_attempted" if marker["outcome"] == "missing" else "unknown" if marker["outcome"] == "ready" else marker["outcome"],
                "expected_fields": marker.get("expected_fields"),
                "read_request": {"issue_key": task["issue_key"], "fields": ["issuetype", *field_ids]},
                "command": {"script": "workflow/jira_watermark.py", "action": marker_action,
                    "issue_key": task["issue_key"], "expected_run_id": task["run_id"],
                    **({"outcome": "unknown"} if marker_action == "complete" else {})},
                "required_input": ["site", "source_ref", "issue", "current_user"],
                "recovery": ("缺 value 不等于 null；显式字段补查。已有意图时，将 Jira 原始字段值（含 REST 回读）直接交给 complete 核验；"
                             "接管时间由 complete 按分钟比较，采集脚本不得逐字比较或改写。仅证实未生效且归属未变才 prepare 重试原载荷")},
            "summary": {"required": summary_required, "publication_id": publication_id, "operation_id": publication.get("operation_id"),
                "status": publication.get("status", "not_attempted"),
                "write_started": "unknown" if publication.get("status") in ("intent", "unknown") else publication.get("status", "not_attempted"),
                "readback_requirements": ["comment_id", "body", "author_account_id", "source_ref"],
                "recovery": "沿原 publication_id/operation_id 回读；未知结果不生成新评论"}}

    if task.get("stage") == "completed":
        progress.update(status="historical", label="任务已完成；接管记录仅供核对",
                        next_step=None, reason="缺失历史回执不重新发起接管；仅核对原操作，无法关联的缺项交研发处理",
                        ownership_note="本任务已完成；历史接管标记不授予新的外部写入权限")
        progress["markers"]["recovery"] = "仅核对原标记操作回执；不补齐或重发标记"
        if marker_action == "prepare":
            progress["markers"].pop("command", None)
    return progress


def impact_action(base, task):
    outstanding = [{key: row[key] for key in ("run_id", "operation_id")}
                   for row in jira_status.pending_field_writes(base, task) if "versions" in row["fields"]]
    if outstanding:
        return {"status": "unknown", "next_action": "maintenance_handoff", "operations": outstanding,
                "reason": "影响版本存在尚未回读的字段写入，先核对原 run 和原操作。"}
    command = ({"script": "projects/tapdata/scripts/affected_versions.py", "action": "plan"}
               if (quality.config(base, task) or {}).get("pr_ready", {}).get("customer_version_inventory")
               else {"script": "workflow/external_sync.py", "action": "impact-readback"})
    return {"command": command,
            "guidance": "先核对影响分析与 Jira versions。按有效授权保留已有有效版本，"
                        "补齐已证实的版本 ID，回读字段及分析评论；字段已齐全时直接回读。"
                        "确无已证实版本时记录原因；写入结果未知先回读原操作。"}


def collaboration_time(value):
    try:
        moment = datetime.fromisoformat(value)
        return moment.isoformat(timespec="seconds") if moment.utcoffset() is not None else "未知"
    except (TypeError, ValueError):
        return "未知"


def collaboration_draft(rows, report, state, rules, add):
    """合并检查点与未同步的执行历史，不改变原验收依据及其回读绑定。"""
    from workflow.quality_write import publication_executions
    pending = {r["checkpoint"]: r for r in rows if r["kind"] == "publication_review"
               and r["next_action"] == "assess_new_information"}
    if report.get("revision") != state["revision"]:
        return
    records = report["publications"]
    if any(record["status"] in ("draft", "confirmed", "intent", "unknown", "created", "deferred")
           and not record.get("delivery_only") for record in records.values()):
        return
    stamps, plans, history = {}, {}, []
    context = report["context"]
    for index, event in enumerate(state["events"]):
        command = event["command"]
        payload = command["payload"]
        if command["action"] == "item":
            plan = payload["plan"]
            plans[plan["id"]] = plan
            continue
        if command["action"] == "execute":
            # 失败或未执行可先随暂停说明，不能等到自动检查点已通过才留痕。
            item_id, run = payload["item_id"], payload["execution"]
            item = report["items"].get(item_id)
            if not item or plans[item_id]["timing"] != "after_fix" or run["raw_result"] == "PASS":
                continue
            if context.get("withdrawn_repositories") and not any(
                    all(entry.get(k) == v for k, v in run.items()) for entry in publication_executions(item, context)):
                continue
            when = ("执行时间 " + collaboration_time(run["executed_at"]) if run.get("executed_at")
                    else "观察时间 " + collaboration_time(run["observed_at"]))
            result = run["raw_result"] + ("（%s）" % run["failure_kind"] if run["raw_result"] == "FAIL" else "")
            line = ("验证历史（仅限当次结果）%s，%s，%s（%s，%s），执行 %s 得到 %s，%s，依据 %s。" %
                    (run["repository"], run["target_revision"], run["case_ref"], run["case_version"], run["method"],
                     run["id"], result, when, run["source_ref"]))
            if not any(r["status"] == "verified" and line in r["body"] for r in records.values()):
                history.append((index, line))
            continue
        if command["action"] in ("checkpoint", "auto_checkpoint"):
            point = command["payload"]["checkpoint"]
        elif command["action"] == "jira_status":
            from workflow import jira_tests
            point = jira_tests.acceptance_checkpoint(rules)
            if report["checkpoints"].get(point, {}).get("mode") != "jira_status":
                continue
        else:
            continue
        stamps[point] = (index, event)
    ordered = sorted(pending, key=lambda point: stamps.get(point, (-1, None))[0])
    blocks = {}
    for point in ordered:
        view = report["checkpoints"][point]
        event = stamps.get(point, (None, None))[1]
        title = view["handoff"]["title"]
        if event:
            stamp = collaboration_time(event["at"])
            version = event["context"]["facts"].get("agenticops_recording_version") or "未知"
            title += "（登记于%s，AgenticOps %s）" % (stamp, version)
            if command_at := event["command"]["payload"].get("decision", {}).get("proof", {}).get("at"):
                title += "，决定时间 " + command_at
        lines = [title, pending[point]["body"]]
        if point == rules["selection_checkpoint"]:
            cases = [item["plan"].get("case_status") for item in report["items"].values()
                     if item["plan"]["timing"] == "after_fix" and item["selected"]]
            if cases:
                lines.append("修复后验收计划共 %d 项，其中复用已有用例 %d 项、拟新增 %d 项。" %
                             (len(cases), cases.count("existing"), cases.count("proposed")))
        if view["mode"] == "automatic":
            candidates = set()
            for item in report["items"].values():
                if item["plan"]["timing"] != "after_fix" or "jira_status" in item:
                    continue
                runs = publication_executions(item, report["context"])
                if runs:
                    candidates.add(runs[-1]["repository"] + " " + runs[-1]["target_revision"])
            if candidates:
                lines.insert(1, "本轮实测版本为" + "、".join(sorted(candidates)) + "。")
            lines.append("以上为执行或关联状态核验，业务验收另行核对。")
        block = "\n".join(lines)
        covered = next((key for key, record in records.items()
                        if record["status"] == "verified" and block in record["body"]), None)
        if covered:
            pending[point]["existing_publication"] = covered
            continue
        blocks[point] = block
    if not blocks and not history:
        return
    ordered = list(blocks)
    parts = [(stamps.get(cp, (-1, None))[0], block) for cp, block in blocks.items()]
    body = "\n\n".join(block for _, block in sorted(parts + history, key=lambda pair: pair[0]))
    snapshots = [pending[cp]["snapshot"] for cp in ordered]
    if history:
        snapshots.append(quality.digest([line for _, line in history]))
    key = "progress-" + quality.digest([state["run_id"], snapshots])[:20]
    if not ordered:
        add(key, "comment", "not_attempted", body=body, next_action="assess_new_information",
            guidance="暂停或交接时按授权核对本轮验证历史，回读普通评论，不代替检查点确认")
    first = pending[ordered[0]] if ordered else rows[-1]
    first.update(included_checkpoints=ordered, quality_revision=state["revision"])
    if key in records:
        first["existing_publication"] = key
    else:
        first["draft_command"] = {"action": "draft", "payload": {"id": key, "body": body}}


def actions(base, task, report=None):
    """从既有事实派生工作清单；查询不写草稿、意图或第二份队列。"""
    from workflow import sync_recovery, jira_ownership, station_takeover
    rules = quality.config(base, task)
    enabled = quality.enabled(task, rules)
    if report is None:
        report = quality.report(quality.load(base, task), rules, quality.context(base, task), base=base, task=task) if enabled else {}
    pending = warnings(base, task, report)
    result = []
    try:
        station_takeover.require_external(base, task)
        jira_ownership.require(base, task["issue_key"])
        active = True
    except ValueError:
        active = False
    try:
        sync_recovery.require_receipt(base, task)
        recovery = True
    except ValueError:
        recovery = False
    try:
        station_takeover.require_external(base, task)
        can_prepare_markers = True
    except ValueError:
        can_prepare_markers = False

    def add(key, kind, state, body=None, record=None, **extra):
        next_action = ("readback" if recovery else "maintenance_handoff") if state == "unknown" else (
            "prepare_with_authorization" if active else "manual_handoff")
        row = {"id": key, "kind": kind, "status": state, "issue_key": task["issue_key"],
               "run_id": task["run_id"], "next_action": next_action,
               "authorization": "复用有效授权；缺少时先取得对应动作授权，不得直接发送", **extra}
        if body is not None:
            row["body"] = body
        if record:
            row["record"] = record
        result.append(row)

    from workflow import jira_collect
    for row in jira_collect.field_sync_actions(base, task):
        if not active and row["status"] != "unknown":
            row["next_action"] = "manual_handoff"
        result.append(dict(row, issue_key=task["issue_key"], run_id=task["run_id"]))
    state = quality.load(base, task)
    publications = report["publications"] if "publications" in report else quality.replay(state)["publications"]
    intake_id = takeover_publication_id(base, task, report.get("publications", {}))
    covered = set()
    for key, record in publications.items():
        if record["status"] in ("verified", "delivered", "not_required"):
            continue
        unknown = record["status"] in ("intent", "unknown", "created")
        cp = record.get("checkpoint")
        # 已发送或不明记录永远沿用原正文；失效且尚未发送的检查点等待新确认。
        if cp:
            covered.add(cp)
        add(key, "comment", "unknown" if unknown else "deferred", record=record,
            checkpoint=cp, refresh_required=not record.get("snapshot_current", False))
        if key == intake_id and not unknown:
            if not active:
                result[-1]["next_action"] = "manual_handoff"
                continue
            if not takeover_sources(base, task):
                result[-1]["next_action"] = "prepare_source"
                continue
            if not jira_watermark.summary_ready(base, task):
                result[-1].update(next_action="verify_takeover_markers", reason="先回读四项接管标记，再恢复摘要")
                continue
            body = takeover_body(task, intake_id, jira_watermark.status(base, task), takeover_sources(base, task))
            if body != record["body"] or not record.get("snapshot_current", False) or record["status"] == "deferred":
                result[-1].update(body=body, next_action="refresh_and_confirm", refresh_required=True)
                continue
        if not unknown and (not record.get("snapshot_current", False) or record["status"] == "deferred"):
            result[-1]["next_action"] = "refresh_and_confirm" if active else "manual_handoff"
            if cp and report.get("checkpoints", {}).get(cp, {}).get("reviewed"):
                result[-1]["body"] = report["checkpoints"][cp]["publication_body"]
    if rules and rules.get("publication_mode") in ("checkpoint", "collaboration"):
        if intake_id not in publications:
            if takeover_sources(base, task) and jira_watermark.summary_ready(base, task):
                add(intake_id, "takeover_comment", "not_attempted",
                    body=takeover_body(task, intake_id, jira_watermark.status(base, task), takeover_sources(base, task)))
        for cp, view in (report.get("checkpoints", {}) if enabled else {}).items():
            if view["reviewed"] and not view["published"] and not view.get("publication_resolved") and cp not in covered:
                key = cp + "-" + quality.digest([task["run_id"], view["publication_body"]])[:20]
                add(key, "checkpoint_comment", "not_attempted", body=view["publication_body"], checkpoint=cp)
                if rules.get("publication_mode") == "collaboration":
                    result[-1].update(kind="publication_review", next_action="assess_new_information",
                        snapshot=view["publication_snapshot"],
                        guidance="有新增协作信息才发布；同轮合并普通草稿，回读后用 publication_decision 关联；无新增信息记录原因和依据，不伪造已发布")
                if any(record["status"] == "verified" and record["body"] == view["publication_body"] for record in publications.values()):
                    result[-1].update(next_action="manual_handoff", reason="相同正文已回读，但当前确认绑定变化；核对原记录，不重复发送")
    if active and task.get("stage") != "completed" and enabled and rules.get("publication_mode") == "collaboration":
        collaboration_draft(result, report, state, rules, add)
    for warning in pending:
        kind = warning["kind"]
        if kind.startswith("comment:") and warning["run_id"] != task["run_id"]:
            key = kind.split(":", 1)[1]
            old = quality.replay(quality.load(base, dict(task, run_id=warning["run_id"])))
            add("previous-run:" + warning["run_id"] + ":" + key, "comment", "unknown", record=old["publications"][key])
            result[-1].update(run_id=warning["run_id"], next_action="maintenance_handoff",
                             reason="旧 run 外部结果未知；仅核对原操作，不借当前 run 发送或保存回执")
            continue
        if kind == "takeover_summary" or kind.startswith(("checkpoint:", "comment:", "jira_fields:")):
            continue
        add(kind, kind, warning["status"], reason=warning["reason"])
        if kind == "affected_versions" and repair_delivery.enabled(task):
            result[-1].update(impact_action(base, task))
        elif kind in ('jira_worklog', 'jira_worklog_timing'):
            result[-1].update(next_action=('readback' if recovery else 'maintenance_handoff')
                             if warning['status'] == 'unknown' else 'inspect_worklog',
                command={'script': 'workflow/jira_worklog.py', 'action': 'status', 'issue_key': task['issue_key']},
                guidance=(warning['reason'] if kind == 'jira_worklog_timing' else
                    '按原工作段 issue/run 查询工时：活动段在切换或等待前 pause；新会话/异常恢复先 recover；'
                    '已结算段在正常节点 prepare 后原生登记并 bind/complete 回读；intent 只回读原意图，不重发；'
                    '不足一分钟保留累计，不能上取整。旧 run 不借当前 run 发送。'),
                worklogs=warning.get('worklogs', []))
        elif kind.startswith("jira_status:"):
            trigger = kind.split(":", 1)[1]
            record = jira_status.load_state(base, task)["attempts"].get(trigger)
            result[-1]["record"] = record
            if record is None:
                result[-1]["status"] = "not_attempted"
            rule = jira_status.config(base, task).get("attempts", {}).get(trigger, {})
            if warning["status"] != "unknown" and task.get("stage") not in rule.get("local_stages", []):
                result[-1]["next_action"] = "manual_handoff"
        elif kind == "agenticops_version":
            record = jira_watermark.status(base, task)
            result[-1]["record"] = record
            if record["outcome"] == "missing":
                result[-1]["status"] = "not_attempted"
            result[-1]["original_target_observed"] = bool(record.get("readback_ref") and (
                jira_watermark.markers_equal(record.get("readback_fields", {}), record["expected_fields"],
                    record["marker_fields"]["begin_at"]) if record.get("marker_version") == 2 else
                record.get("readback_ref") and record.get("readback_value") == record.get("version")))
            result[-1]["current_version_sync"] = "同一 run 保留原接管版本与时间；回执不改变原目标"
    progress = takeover_progress(base, task, publications,
        summary_required=bool(rules) and rules.get("publication_mode") in ("checkpoint", "collaboration")
                         and jira_watermark.config(base).get("schema_version") == 2)
    for row in result:
        if row["kind"] == "agenticops_version" and jira_watermark.config(base).get("schema_version") == 2:
            row.update(progress["markers"])
            if "command" not in row or row["command"]["action"] == "prepare":
                row["next_action"] = "read_fields_then_prepare" if can_prepare_markers else "manual_handoff"
            else:
                row["next_action"] = "readback" if recovery else "manual_handoff"
        if row["id"] == intake_id:
            row["quality_revision"] = quality.load(base, task)["revision"]
            row["readback_requirements"] = progress["summary"]["readback_requirements"]
            record = publications.get(intake_id, {})
            # 在途只能回读；受阻动作不再附带可被误执行的写命令。
            if record.get("status") in ("intent", "unknown", "created"):
                if recovery:
                    row["quality_command"] = {"action": "readback", "payload": {"id": intake_id,
                        "operation_id": record["operation_id"], "site": record["site"], "issue_key": task["issue_key"]}}
                    if record.get("body_transport"):
                        row["quality_command"]["payload"]["body_representation"] = record["body_transport"]
                    row["required_input"] = progress["summary"]["readback_requirements"]
            elif active and progress["steps"]["source"] and progress["steps"]["markers"]:
                if "body" in row:
                    row["draft_command"] = {"action": "draft", "payload": {"id": intake_id, "body": row["body"]}}
                elif record.get("snapshot_current") and record.get("status") in ("draft", "confirmed"):
                    action = "confirm" if record["status"] == "draft" else "prepare_write"
                    row["quality_command"] = {"action": action, "payload": {"id": intake_id, "digest": record["digest"]}}
                    row["required_input"] = (["proof（复用已有有效授权来源）"] if action == "confirm" else
                                             ["takeover_snapshot（同一连接最新原生标记及登录用户回读）"])
    if task.get("stage") == "completed":
        for row in result:
            row["authorization"] = "仅核对原操作回执；本任务不新增外部发送"
            if row["next_action"] not in ("readback", "readback_fields", "maintenance_handoff"):
                row["next_action"] = "manual_handoff"
                row["reason"] = "缺少可恢复的原操作回执；交研发核对历史缺项，本任务不补写同步"
                row.pop("guidance", None)
    # 评论来源及正文仍在 prepare_write 检查；查询不把本地绝对路径加入对外正文。
    return {"takeover": progress, "sync_actions": result, "warnings": pending, "sync_diagnostics": [],
            "sync_boundary": "任务已完成；仅核对原操作回执，不新增发送" if task.get("stage") == "completed" else "只读待办不是写入成功；按授权原生执行并回读，未知结果不重发"}


def safe_actions(base, task, report=None):
    """展示失败不覆盖已成功的本地变更；安全判定不得使用此容错出口。"""
    try:
        return actions(base, task, report)
    except (ValueError, OSError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        return {"takeover": {"status": "historical" if task.get("stage") == "completed" else "pending", "label": "任务已完成；历史回执待核对" if task.get("stage") == "completed" else "接管待收尾", "reason": "证据未能完整读取", "independent_read_only_allowed": True}, "sync_actions": [], "sync_diagnostics": ["同步待办生成失败（%s），请运行 external_sync.py status 核查；不得重试已成功的本地变更" % type(error).__name__]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("status", "readback", "impact-readback", "line-readback"))
    parser.add_argument("--issue-key", required=True)
    parser.add_argument("--dir", default=".")
    parser.add_argument("--expected-run-id")
    parser.add_argument("--input")
    args = parser.parse_args()
    try:
        issue = task_store.resolve_issue(args.dir, args.issue_key)
        with task_store.task_run_lock(args.dir, issue, execution=args.command != "status"):
            task = task_store.read_task(args.dir, issue)
            if args.command != "status":
                task_store.check_expected_run(args.dir, issue, args.expected_run_id)
                task_store.require_development(args.dir, task)
                if not args.input:
                    raise ValueError("回读需要 --input")
                payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
                if args.command == "readback":
                    result = record_readback(args.dir, task, payload)
                else:
                    from workflow import jira_collect, project_rules
                    jira_collect.require_safe(project_rules.load_admission(station=args.dir), payload, "修复线回读")
                    if args.command == "impact-readback":
                        result = save_receipt(args.dir, task, "repair_impact", repair_delivery.impact_receipt(task, payload))
                    else:
                        result = save_receipt(args.dir, task, "repair_line", repair_delivery.line_receipt(args.dir, task, payload))
            else:
                result = {**actions(args.dir, task),
                          "fact_digests": {key: quality.digest(value) for key, value in task.get("facts", {}).items()}}
                if repair_delivery.enabled(task):
                    result["draft_pr_blockers"] = repair_delivery.impact_problems(args.dir, task)
                    result["repair_line"] = load(args.dir, task).get("repair_line")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, KeyError, TypeError, OSError) as error:
        print("错误：%s" % error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

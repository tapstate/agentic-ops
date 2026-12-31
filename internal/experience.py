#!/usr/bin/env python3
"""按已核实的脱敏快照分析研发协作。仅读取输入，不联网、不建账、不推断未观测的人时。

--example 给出两组隔离示例。每次只分析一种对照。tasks 覆盖全部入组任务，
id 为站点和任务 ID 的稳定代号，pair、stratum 与 comparison_ref 在比较前确定。
source_ref 等引用由取数人核实后填写。事件 id 使用原始动作或来源标识，不用重试编号。
events 使用事实发生时间 at，时间未知可缺省。required_stages 仅列当前已到期阶段。
原有方式对照用 kind=original 且 version 为事先约定并有来源的流程代号，不能从缺少接管记录推断。
同一请求的时点可选 project_opened_at、dialog_at、advice_at、source_ready_at、environment_ready_at。
请求中的 extra_projects、manual_directory_changes、repeated_inputs 分别为另开项目、手动切目录、重复输入次数。
每轮人工回应仅记一条 reply，reason 用 decision、acceptance、materials、troubleshooting 标识主因。
按任务提供可核实的新增 Jira 评论 ID 列表 comment_ids，重复投递同一内容的不同评论按实际条数保留。
请求 source_ref 还可核实约定验收 accepted_at、Jira 同步完成 jira_synced_at、全部必需 PR 的
required_prs（代号到合并时刻，未合并或未核实填 null）及等待 waits（start、end 区间，已核实无等待用 []）。
按请求报告秒数，n 为有据样本，unknown 为缺证数。等待合并重叠区间，不从自然历时推算人时。
直接办理和交接恢复的成功率仅以已核实的布尔结果为分母（*_known），缺证数单列（*_unknown），无分母时为 null。
同一工时 ID 的记录冲突时，组内 visible 总秒数和归属率为 null，verified_subtotal 仅统计无冲突记录。
质量复核 quality_review_ref 覆盖 followup。returns、reopens、escapes 分别从首次提审或送验 submitted_at、
首次可重开 reopenable_at、实际部署 deployed_at 起，提供完整观察截止 observed_until 和事件时间列表 events。
同因复发 recurrences 与上线遗漏 escapes 均从实际部署时刻起算，按核实的归因分别统计。
已核实未进入该环节用 {"exposed":false}，未知留空。全组统一 observation_days（默认 30），窗口含起点不含终点。
仅观察满窗且有据的任务进入分母 n，受影响任务每票计一次。确有退化另给 regression_ref。
fields 只提供已盘点字段，state 可为 valid、missing、stale、placeholder、unread、conflict。
各检查项只给同一确认范围的最终回读，首轮失败另标。工时 category 从原生正文的环节核实。
人工抽样默认不提供，须逐票有同意依据。区间仅含实际操作，确认零投入时提供 zero_ref。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
import math
from pathlib import Path
import re
from statistics import median
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workflow.jira_worklog import CATEGORIES, MCP_PROPERTY, PROPERTY


def text(value):
    return isinstance(value, str) and bool(value.strip())


def instant(value):
    if text(value):
        try:
            at = datetime.fromisoformat(value)
            if at.utcoffset() is not None:
                return at.timestamp()
        except (ValueError, OverflowError):
            pass
    return None


def rate(count, total):
    return count / total if total else None


def unique(rows):
    """重复来源只计一次，冲突对象不能靠取第一条或最后一条裁决。"""
    items, conflicts = {}, set()
    repeats = 0
    for row in rows:
        key = row.get("id")
        if not text(key):
            raise ValueError("每条记录需要稳定 id")
        if key in items:
            if row != items[key]:
                conflicts.add(key)
            else:
                repeats += 1
        items[key] = row
    return [row for key, row in items.items() if key not in conflicts], repeats, len(conflicts)


def human_minutes(tasks):
    """只采用同意且完整观测的主动操作区间。同人跨票重叠无法拆分时两票均不计入配对。"""
    per_person, totals, ambiguous = defaultdict(list), {}, set()
    for key, task in tasks.items():
        sample = task.get("effort") or {}
        if not text(sample.get("consent_ref")) or not text(sample.get("source_ref")):
            continue
        if sample.get("complete") is True and (sample.get("intervals") or text(sample.get("zero_ref"))):
            totals[key] = 0
        for row in sample.get("intervals", []):
            start, end = instant(row.get("start")), instant(row.get("end"))
            if not text(row.get("person")) or start is None or end is None or end <= start:
                ambiguous.add(key)
                continue
            per_person[row["person"]].append((start, end, key))
    for rows in per_person.values():
        active = {}
        for start, end, key in sorted(rows):
            active = {k: stop for k, stop in active.items() if stop > start}
            if active.keys() - {key}:
                ambiguous.update(active)
                ambiguous.add(key)
            last = active.get(key, start)
            if key in totals:
                totals[key] += max(0, end - last)
            active[key] = max(last, end)
    return {k: seconds / 60 for k, seconds in totals.items() if k not in ambiguous}, ambiguous


def participation(task):
    events, retries, conflicts = unique(task.get("events", []))
    gaps = bool(conflicts or task.get("history_complete") is not True)
    kinds, versions, stages, requests, replies = set(), set(), set(), set(), set()
    origins = defaultdict(set)
    reasons = Counter()
    timeline = []
    for event in events:
        kind = event.get("kind")
        if not text(event.get("source_ref")):
            gaps = True
            continue
        if kind == "takeover":
            begin = instant(event.get("begin_at"))
            if not (text(event.get("run_id")) and text(event.get("station")) and
                    text(event.get("version")) and begin is not None):
                gaps = True
                continue
            # 沿用接管标记的 UTC 分钟精度，不用后续执行版本倒推接管起点。
            origins[event["run_id"]].add((event["station"], begin // 60))
        elif kind == "backfill":
            if not text(event.get("change_ref")) or not text(event.get("assistance_ref")):
                gaps = True
                continue
        elif kind not in ("stage", "request", "reply", "handoff", "original"):
            gaps = True
            continue
        kinds.add(kind)
        at = instant(event.get("at"))
        version = event.get("version")
        if text(version):
            versions.add(version)
        elif kind in ("stage", "backfill", "handoff", "original"):
            gaps = True
        phase = event.get("stage")
        if kind not in ("request", "reply") and at is not None and text(phase) and text(event.get("result")):
            stages.add(phase)
        if kind == "request":
            requests.add(event["id"])
        if kind == "reply":
            replies.add(event["id"])
            reason = event.get("reason")
            reasons[reason if reason in ("decision", "acceptance", "materials", "troubleshooting") else "unknown"] += 1
        links = {k: event[k] for k in ("run_id", "station", "begin_at", "change_ref", "assistance_ref")
                 if text(event.get(k))}
        timeline.append({"id": event["id"], "kind": kind, "at": event["at"] if at is not None else None,
                         "stage": phase, "result": event.get("result"), "version": version,
                         "source_ref": event["source_ref"], **links})
    conflicting_runs = sorted(run for run, facts in origins.items() if len(facts) > 1)
    if gaps or conflicting_runs or ("original" in kinds and kinds & {"stage", "handoff", "takeover", "backfill"}):
        method, gaps = "待核实", True
    elif "takeover" in kinds:
        method = "正式接管"
    elif kinds & {"handoff", "stage"}:
        method, gaps = "待核实", True
    elif "backfill" in kinds:
        method = "仅协助补录"
    elif "original" in kinds:
        method = "已核实原有方式"
    else:
        method = "无可核实记录"
    required = task.get("required_stages")
    missing = sorted(set(required) - stages) if isinstance(required, list) and required else None
    comments = task.get("comment_ids")
    return {"participation": method, "versions": sorted(versions), "mixed": len(versions) > 1,
            "reply_reasons": dict(reasons),
            "new_comments": len(set(comments)) if isinstance(comments, list) and all(map(text, comments)) else None,
            "retry_count": retries, "conflicting_events": conflicts, "conflicting_runs": conflicting_runs, "gaps": gaps,
            "missing_stages": missing, "requests": len(requests) if requests else None,
            "replies": len(replies) if replies or task.get("interaction_complete") is True else None,
            "timeline": sorted(timeline, key=lambda e: instant(e["at"]) if e["at"] else math.inf)}


def field_status(task):
    values, _, conflicts = unique(task.get("fields", []))
    counts, gaps = Counter(), {}
    if "fields" not in task:
        counts["unread_inventories"] += 1
    for field in values:
        name, status = field["id"], field.get("state")
        if field.get("due") is False or field.get("applicable") is False:
            counts["not_due_or_na"] += 1
            continue
        if field.get("due") is not True or field.get("applicable") is not True:
            counts["unknown_scope"] += 1
            gaps[name] = "unknown_scope"
            continue
        counts["due"] += 1
        if status not in ("missing", "stale", "placeholder", "conflict", "unread", "valid"):
            status = "unread"
        if status == "valid" and (not text(field.get("readback_ref")) or not text(field.get("source_ref"))
                                  or field.get("current") is not True):
            status = "unverified"
        counts[status] += 1
        if status != "valid":
            gaps[name] = status
    counts["conflicting_fields"] += conflicts
    return counts, gaps


def quality_counts(task):
    cases, _, conflicts = unique(task.get("checks", []))
    counts = Counter(required=len(cases) + conflicts, unknown=conflicts)
    for case in cases:
        raw = case.get("result")
        bound = text(case.get("source_ref")) and text(case.get("candidate"))
        if not bound or raw not in ("pass", "fail", "not_run", "skipped"):
            raw = "unknown"
        if raw in ("pass", "fail") and (case.get("executed_candidate") != case["candidate"]
                                        or type(case.get("executed_count")) is not int
                                        or case["executed_count"] <= 0 or not text(case.get("report_ref"))):
            raw = "unknown"
        counts[raw] += 1
        for flag in ("first_failure", "status_accept", "human_accept", "exception"):
            if bound and text(case.get(flag + "_ref")):
                counts[flag] += 1
    counts["human_accept_unverified"] = counts["required"] - counts["human_accept"]
    return counts


def worklogs(task):
    entries, _, conflicts = unique(task.get("worklogs", []))
    matching = defaultdict(list)
    subtotal = 0
    for row in entries:
        seconds = row.get("timeSpentSeconds")
        if type(seconds) is not int or seconds <= 0:
            raise ValueError("工时秒数应为正整数")
        subtotal += seconds
        ids = [p.get("value", {}).get("id") for p in row.get("properties", [])
               if p.get("key") in (PROPERTY, MCP_PROPERTY) and isinstance(p.get("value"), dict)]
        if len(ids) == 1 and text(ids[0]) and re.fullmatch("[a-f0-9]{64}", ids[0]):
            matching[ids[0]].append(seconds if row.get("category") in CATEGORIES and text(row.get("source_ref")) else None)
    # 同一 Jira ID 的原始记录冲突时可见总秒数未知。不同 ID 的归属属性碰撞仍有可见工时。
    return Counter(verified_subtotal=subtotal, attributed=sum(rows[0] for rows in matching.values() if len(rows) == 1 and rows[0] is not None),
                   conflicting_entries=conflicts,
                   conflicts=conflicts + sum(len(rows) > 1 for rows in matching.values()))


def request_seconds(row, key):
    start = instant(row.get("project_opened_at" if key == "dialog" else "at"))
    if start is None:
        return None
    if key == "wait":
        if not isinstance(row.get("waits"), list):
            return None
        spans = []
        for span in row["waits"]:
            if not isinstance(span, dict):
                return None
            left, right = instant(span.get("start")), instant(span.get("end"))
            if left is None or right is None or not start <= left < right:
                return None
            spans.append((left, right))
        total, last = 0, start
        for left, right in sorted(spans):
            total += max(0, right - max(left, last))
            last = max(last, right)
        return total
    if key == "all_prs_merged":
        prs = row.get("required_prs")
        if not isinstance(prs, dict) or not prs or not all(text(k) for k in prs):
            return None
        ends = [instant(value) for value in prs.values()]
        end = max(ends) if None not in ends else None
    else:
        end = instant(row.get(key + "_at"))
    return end - start if end is not None and end >= start else None


def session_cost(tasks):
    """同一委托的重试及恢复不增加请求，缺起止点不参与耗时分位数。"""
    samples = defaultdict(list)
    for task in tasks:
        for event in unique(task.get("events", []))[0]:
            if event.get("kind") == "request" and text(event.get("source_ref")):
                dimension = tuple(event.get(k) or "未知" for k in ("platform", "version", "path"))
                samples[(task["group"], *dimension)].append(event)
    result = []
    for (group, platform, version, path), rows in sorted(samples.items()):
        station = [r for r in rows if r.get("requires_station") is True]
        handoffs = [r for r in rows if r.get("handoff_started") is True]
        summary = {"group": group, "platform": platform, "version": version, "path": path, "requests": len(rows),
                   "needs_station": len(station), "handoffs": len(handoffs),
                   "station_need_unknown": sum(type(r.get("requires_station")) is not bool for r in rows)}
        for name, field, eligible in (("direct", "direct", station), ("resumed", "handoff_resumed", handoffs)):
            known = [r[field] for r in eligible if type(r.get(field)) is bool]
            summary[name + "_known"] = len(known)
            summary[name + "_unknown"] = len(eligible) - len(known)
            summary[name + "_rate"] = rate(sum(known), len(known))
        for key in ("extra_projects", "manual_directory_changes", "repeated_inputs"):
            values = [row[key] for row in rows if type(row.get(key)) is int and row[key] >= 0]
            summary[key] = {"n": len(values), "unknown": len(rows) - len(values),
                            "total": sum(values) if values else None}
        for key in ("dialog", "advice", "source_ready", "environment_ready",
                    "accepted", "all_prs_merged", "jira_synced", "wait"):
            times = [seconds for row in rows if (seconds := request_seconds(row, key)) is not None]
            summary[key + "_seconds"] = {"n": len(times), "unknown": len(rows) - len(times),
                                         "median": median(times) if times else None,
                                         "p90": sorted(times)[math.ceil(.9 * len(times)) - 1] if times else None}
        result.append(summary)
    return result


EXPOSURES = {"returns": "submitted_at", "reopens": "reopenable_at", "escapes": "deployed_at",
             "recurrences": "deployed_at"}


def followup_state(task, metric, days):
    row = (task.get("followup") or {}).get(metric) or {}
    if not text(task.get("quality_review_ref")):
        return "unknown"
    if row.get("exposed") is False:
        return "unknown" if row.get(EXPOSURES[metric]) or row.get("events") else "unexposed"
    start, until = instant(row.get(EXPOSURES[metric])), instant(row.get("observed_until"))
    if start is None or until is None or until < start:
        return "unknown"
    end = start + days * 86400
    if until < end:
        return "pending"
    if not isinstance(row.get("events"), list):
        return "unknown"
    events = [instant(value) for value in row["events"]]
    if any(at is None or not start <= at <= until for at in events):
        return "unknown"
    return "affected" if any(at < end for at in events) else "clear"


def analyse(data):
    days = data.get("observation_days", 30)
    if type(days) is not int or days < 1:
        raise ValueError("观察天数应为正整数")
    tasks, repeats, conflicts = unique(data["tasks"])
    if conflicts:
        raise ValueError("同票的入组或取数材料冲突，先核对原始记录")
    tasks = {row["id"]: row for row in tasks}
    observed, ambiguous = human_minutes(tasks)
    result, by_pair = {}, defaultdict(dict)
    groups = ("baseline", "candidate")
    stats = {}
    for group in groups:
        totals = Counter()
        quality, fields, logs = Counter(), Counter(), Counter()
        windows = {metric: dict(affected=0, clear=0, unexposed=0, pending=0, unknown=0) for metric in EXPOSURES}
        minutes, unfinished = [], []
        for key, task in tasks.items():
            if task.get("group") not in groups:
                raise ValueError("任务分组应为 baseline 或 candidate")
            if task["group"] != group:
                continue
            info = participation(task)
            status = task.get("outcome") if text(task.get("outcome_ref")) else None
            if status not in ("completed", "cancelled", "unfinished"):
                status = "unknown"
            tracked = (not info["gaps"] and info["missing_stages"] == [] and status != "unknown"
                       and text(task.get("entry_ref")) and text(task.get("scope_ref")))
            totals.update(["enrolled", status, info["participation"]])
            totals["mixed"] += info["mixed"]
            totals["traceable"] += tracked
            totals["observed"] += key in observed
            totals["retries"] += info["retry_count"]
            if key in observed:
                minutes.append(observed[key])
                if status != "completed":
                    unfinished.append(observed[key])
            current_fields, gaps = field_status(task)
            fields.update(current_fields)
            logs.update(worklogs(task))
            checks = quality_counts(task)
            quality.update(checks)
            if "worklogs" not in task:
                logs["unread_tasks"] += 1
            info["followup"] = {metric: followup_state(task, metric, days) for metric in EXPOSURES}
            for metric, state in info["followup"].items():
                windows[metric][state] += 1
            if text(task.get("regression_ref")):
                totals["regressions"] += 1
            if (any(state in ("pending", "unknown") for state in info["followup"].values()) or
                    (not checks["required"] and not text(task.get("quality_na_ref")))):
                totals["quality_pending"] += 1
            info.update(group=group, outcome=status, traceable=tracked, field_gaps=gaps, checks=dict(checks),
                        minutes=observed.get(key), overlapping=key in ambiguous)
            result[key] = info
            if text(task.get("pair")):
                pair = by_pair[task["pair"]]
                if group in pair:
                    raise ValueError("同组多张票绑定同一配对，需先消除歧义")
                pair[group] = task
        n = totals["enrolled"]
        for name in ("enrolled", "completed", "unfinished", "cancelled", "unknown"):
            totals.setdefault(name, 0)
        for counts in windows.values():
            counts["n"] = counts["affected"] + counts["clear"]
            counts["rate"] = rate(counts["affected"], counts["n"])
        visible = None if logs["conflicting_entries"] else logs["verified_subtotal"]
        stats[group] = dict(counts=dict(totals), followup=windows, completion=rate(totals["completed"], n),
            traceability=rate(totals["traceable"], n), observation_coverage=rate(totals["observed"], n),
            observed_minutes=sum(minutes) if minutes else None,
            unfinished_observed_minutes=sum(unfinished) if unfinished else None,
            fields=dict(fields), valid_field_rate=None if fields["conflicting_fields"] else rate(fields["valid"], fields["due"]),
            worklog_seconds=dict(logs, visible=visible),
            worklog_attribution=rate(logs["attributed"], visible),
            checks=dict(quality), check_rates={k: rate(value, quality["required"]) for k, value in (
                ("executed", quality["pass"] + quality["fail"]), ("passed", quality["pass"]),
                ("status_accepted", quality["status_accept"]), ("human_accepted", quality["human_accept"]))})
    pairs, excluded = [], {}
    for pair, sides in by_pair.items():
        if len(sides) != 2:
            excluded[pair] = "配对缺一侧"
            continue
        left, right = [sides[g] for g in groups]
        if not text(left.get("stratum")) or left["stratum"] != right.get("stratum"):
            excluded[pair] = "接手条件或比较口径不同"
            continue
        if any(result[t["id"]]["outcome"] != "completed" for t in (left, right)):
            excluded[pair] = "未到共同终点"
            continue
        if any(not result[t["id"]]["traceable"] for t in (left, right)):
            excluded[pair] = "缺参与范围、起点或阶段事实"
            continue
        if any(t["id"] not in observed for t in (left, right)):
            excluded[pair] = "人工投入未观测或归属不明"
            continue
        actual = [result[t["id"]]["versions"] for t in (left, right)]
        if (actual[0] == actual[1]
                or any(v != [data.get("versions", {}).get(g)] for v, g in zip(actual, groups))):
            excluded[pair] = "执行版本混用、缺失或与分组不符"
            continue
        a, b = observed[left["id"]], observed[right["id"]]
        pairs.append({"pair": pair, "baseline": a, "candidate": b, "saved": a - b})
    before = median(row["baseline"] for row in pairs) if pairs else None
    after = median(row["candidate"] for row in pairs) if pairs else None
    delta = median(row["saved"] for row in pairs) if pairs else None
    slower = sum(row["saved"] < 0 for row in pairs)
    saved = sum(row["saved"] for row in pairs) if pairs else None
    reduction = (before - after) / before if before else None
    concerns = []
    if not text(data.get("cohort_ref")) or not text(data.get("comparison_ref")):
        concerns.append("缺独立入组或共同终点及观察窗口依据")
    if len(pairs) < 20 or any((s["traceability"] or 0) < .9 for s in stats.values()):
        concerns.append("未达建议样本或过程可还原目标")
    if any(s["counts"]["completed"] > len(pairs) for s in stats.values()):
        concerns.append("存在未纳入配对的完成任务，需核对分组与缺失偏差")
    if any(s["counts"].get("unknown") or s["observation_coverage"] != 1 for s in stats.values()):
        concerns.append("存在缺测或结局未知，不外推全组")
    if any(s["worklog_seconds"].get("conflicting_entries") for s in stats.values()):
        concerns.append("同一工时记录存在冲突，无法核实工时归属比例")
    if any(s["fields"].get(k) for s in stats.values()
           for k in ("unread_inventories", "unknown_scope", "conflicting_fields", "unread", "unverified", "conflict")):
        concerns.append("字段适用范围、来源或回读缺证，需核实有效性")
    before_fields, after_fields = (stats[g]["valid_field_rate"] for g in groups)
    if before_fields is not None and after_fields is not None and after_fields < before_fields:
        concerns.append("候选组到期字段核实有效的比例下降")
    before_accept, after_accept = (stats[g]["check_rates"]["human_accepted"] for g in groups)
    if before_accept is not None and after_accept is not None and after_accept < before_accept:
        concerns.append("候选组有研发验收依据的应测场景比例下降")
    if any(s["checks"].get("human_accept_unverified") for s in stats.values()):
        concerns.append("部分应测场景尚未核实研发验收，缺证不能推断验收结论")
    if any(row["affected"] or not row["n"] or row["unknown"] or row["pending"]
           for s in stats.values() for row in s["followup"].values()):
        concerns.append("存在退回、重开、同因复发或上线遗漏，或缺少可比较的完整观察窗口，需分项核实")
    if any(s["counts"].get("regressions") or s["counts"].get("quality_pending")
           or s["checks"].get("unknown") or s["checks"].get("fail")
           or s["checks"].get("skipped") or s["checks"].get("not_run") for s in stats.values()):
        concerns.append("质量退化或观察证据不足")
    if all(stats[g]["completion"] is not None for g in groups) and stats["candidate"]["completion"] < stats["baseline"]["completion"]:
        concerns.append("同期限完成率下降")
    if reduction is None or reduction < .15:
        concerns.append("无有效降幅或未达建议的中位数降幅")
    if pairs and (delta <= 0 or saved < 0 or slower * 2 > len(pairs)):
        concerns.append("逐对节省或总投入未改善，不能据组中位数判定提效")
    return {"tasks": result, "groups": stats, "observation_days": days, "session_cost": session_cost(tasks.values()),
            "duplicate_inputs": repeats, "pairs": pairs, "excluded": excluded,
            "baseline_median": before, "candidate_median": after, "relative_reduction": reduction,
            "paired_median_saved": delta, "slower_share": rate(slower, len(pairs)), "total_saved": saved,
            "concerns": concerns, "note": "仅描述已核实样本。人工投入只来自自愿观察，工时只用于核对记录。不得据此自动放行或推广。"}


def example():
    """仅供了解输入形状，时间线、任务和引用均为模拟。"""
    sample = {"cohort_ref": "fixture:入组清单", "comparison_ref": "fixture:相同起点及30天内完成验收",
              "versions": {"baseline": "v1", "candidate": "v2"}, "tasks": []}
    for group, version in sample["versions"].items():
        sample["tasks"].append({
            "id": "fixture/" + group, "group": group, "pair": "p1", "stratum": "缺陷、单仓、已有分支",
            "outcome": "completed", "outcome_ref": "fixture:验收", "entry_ref": "fixture:接手",
            "scope_ref": "fixture:确认范围", "quality_review_ref": "fixture:质量复核",
            "followup": {
                "returns": {"submitted_at": "2026-12-01T09:12Z", "observed_until": "2027-01-01T00:00Z", "events": []},
                "reopens": {"reopenable_at": "2026-12-01T11:00Z", "observed_until": "2027-01-01T00:00Z", "events": []},
                "recurrences": {"deployed_at": "2026-12-01T13:00Z", "observed_until": "2027-01-01T00:00Z", "events": []},
                "escapes": {"deployed_at": "2026-12-01T13:00Z", "observed_until": "2027-01-01T00:00Z", "events": []}},
            "history_complete": True, "required_stages": ["方案"],
            "events": [
                {"id": "request-1", "kind": "request", "source_ref": "fixture:请求",
                 "extra_projects": 0, "manual_directory_changes": 0, "repeated_inputs": 1,
                 "at": "2026-12-01T09:00Z", "advice_at": "2026-12-01T09:03Z",
                 "waits": [{"start": "2026-12-01T09:12Z", "end": "2026-12-01T09:20Z"}],
                 "accepted_at": "2026-12-01T09:30Z", "jira_synced_at": "2026-12-01T11:00Z",
                 "required_prs": {"product": "2026-12-01T10:45Z", "tests": "2026-12-01T10:30Z"},
                 "requires_station": True, "direct": True, "platform": "fixture", "path": "热缓存", "version": version},
                {"id": "takeover-1", "kind": "takeover", "source_ref": "fixture:四项接管历史",
                 "at": "2026-12-01T09:01Z", "begin_at": "2026-12-01T09:01Z",
                 "run_id": "test-run", "station": "test-station", "version": version},
                {"id": "phase-1", "kind": "stage", "stage": "方案", "result": "已确认",
                 "at": "2026-12-01T09:03Z", "source_ref": "fixture:协作评论", "version": version}],
            "fields": [{"id": "Issue Analysis", "applicable": True, "due": True, "state": "valid",
                        "source_ref": "fixture:确认方案", "readback_ref": "fixture:实际字段", "current": True}],
            "checks": [{"id": "c1", "result": "pass", "source_ref": "fixture:验收计划", "candidate": version,
                        "executed_count": 1, "executed_candidate": version, "report_ref": "fixture:报告", "human_accept_ref": "fixture:确认"}],
            "worklogs": [{"id": "1", "category": "plan", "source_ref": "fixture:工时", "timeSpentSeconds": 600, "properties": [{"key": PROPERTY, "value": {"id": "b" * 64}}]}],
            "effort": {"consent_ref": "fixture:自愿采样", "source_ref": "fixture:独立观察", "complete": True,
                       "intervals": [{"person": group + "-1", "start": "2026-12-01T09:00Z",
                                      "end": "2026-12-01T09:10Z" if group == "baseline" else "2026-12-01T09:08Z"}]}})
    return sample


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--input", type=Path, help="本地 JSON 取数快照，勿放入凭据或原始日志")
    choice.add_argument("--example", action="store_true", help="输出完整的合成输入样例")
    args = parser.parse_args()
    try:
        report = example() if args.example else analyse(json.loads(args.input.read_text(encoding="utf-8")))
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    except (OSError, KeyError, TypeError, AttributeError, OverflowError, UnicodeError, json.JSONDecodeError):
        parser.error("无法读取取数快照，请检查编码、必需字段或类型。可用 --example 查看格式")
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()

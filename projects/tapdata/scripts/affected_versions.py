#!/usr/bin/env python3
"""采集客户在用版本、复用影响证据及准备 Jira 影响版本的回写。"""
from __future__ import annotations

# 产品入口：先取得租约，再重新加载本版脚本。
if __name__ == "__main__" and not globals().get("_AO_PRODUCT_ENTRY"):
    from pathlib import Path as _AoPath
    _ao_loader = _AoPath(__file__).resolve().parents[3] / "bootstrap/product_access.py"
    _ao_namespace = {"__file__": str(_ao_loader), "_AO_LOADER_SOURCE": _ao_loader.read_bytes()}
    exec(compile(_ao_namespace["_AO_LOADER_SOURCE"], str(_ao_loader), "exec"), _ao_namespace)
    raise SystemExit(_ao_namespace["python_entry"](__file__))

import argparse
import csv
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from gate import engine
from workflow import (authorization, engineering_baseline as baseline, external_sync, jira_collect, jira_status,
                      pr_ready, project_rules, quality, repair_delivery, station_source, task_store)


def sheet_read(url):
    sheet, = parse_qs(urlsplit(url).query).get("sheet", [])
    local = Path.home() / ".local/bin/lark-cli"
    env = dict(os.environ)
    if local.is_file():
        env.setdefault("HERMES_HOME", str(Path.home() / ".hermes"))
    command = [str(local) if local.is_file() else "lark-cli", "sheets", "+csv-get", "--as", "user",
               "--url", url, "--sheet-id", sheet, "--max-chars", "200000"]
    try:
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=45)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("无法使用飞书 CLI 读取客户版本清单") from error
    if result.returncode:
        raise ValueError("飞书 CLI 读取失败（退出码 %d），请核对登录、权限及清单链接" % result.returncode)
    return json.loads(result.stdout)


def inventory(url, response):
    if response.get("ok") is not True or not isinstance(response.get("data"), dict):
        raise ValueError("需要飞书客户版本清单的原生成功响应")
    data = response["data"]
    revision = data.get("revision")
    if type(revision) is not int or revision < 0:
        raise ValueError("飞书客户版本清单缺少修订号")
    annotated = data["annotated_csv"]
    if not isinstance(annotated, str):
        raise ValueError("飞书客户版本清单未返回表格数据")
    # 用 CSV 解析引号与跨行单元格。只保留版本覆盖所需列。
    numbered = bool(re.match(r"^\[row=\d+\] ", annotated))
    if numbered:
        annotated = re.sub(r"(?m)^\[row=(\d+)\] ", r"\1,", annotated)
    elif annotated.startswith(" "):
        annotated = re.sub(r"(?m)^ ", "", annotated)
    rows = csv.reader(io.StringIO(annotated), strict=True)
    header = next(rows, [])
    columns = ("环境", "使用状态", "Jira 对照版本", "登记月份")
    if any(header.count(field) != 1 for field in columns):
        raise ValueError("飞书客户版本清单缺少唯一的环境、使用状态、Jira 对照版本或登记月份表头")
    env_col, status_col, version_col, month_col = (header.index(field) for field in columns)
    problems = []
    if data.get("has_more") is not False or data.get("truncated"):
        problems.append("飞书清单读取被截断或未确认完整")
    region = re.fullmatch(r"[A-Z]+1:[A-Z]+(\d+)", data.get("current_region", ""))
    actual = re.fullmatch(r"[A-Z]+1:[A-Z]+(\d+)", data.get("actual_range", ""))
    if not region or not actual or int(actual[1]) < int(region[1]):
        problems.append("飞书清单实际读取范围未覆盖登记区域")
    versions = {}
    row_indices = data.get("row_indices", [])
    for index, row in enumerate(rows, 1):
        row_number = row[0] if numbered and row else (row_indices[index] if index < len(row_indices) else "?")
        if not row:
            continue
        if not any(cell.strip() for cell in row[int(numbered):]):
            continue
        if len(row) <= max(env_col, status_col, version_col, month_col):
            problems.append("飞书第 %s 行缺少版本清单列" % row_number)
            continue
        status, version = row[status_col].strip(), row[version_col].strip()
        if status in ("计划升级", "计划部署", "已停用", "停用"):
            continue
        if status != "在用" or not version:
            problems.append("飞书第 %s 行缺少可识别的使用状态或在用版本" % row_number)
            continue
        versions.setdefault(version, []).append([row[env_col].strip(), row[month_col].strip()])
    return {"inventory_url": url, "inventory_revision": str(revision), "inventory_complete": not problems,
            "in_use_versions": sorted(versions), "inventory_problems": problems,
            "version_contexts": {version: baseline.digest(sorted(contexts)) for version, contexts in versions.items()}}


def evidence_for_releases(base, task, model, versions):
    """只将已证实的判定移用于触发源码相同、发布映射明确的版本。"""
    repository = model["repository"]
    if repository not in {repo["repository"] for repo in task.get("repositories", [])}:
        raise ValueError("发布证据的仓库未登记在当前任务")
    root = station_source.repository_path(base, repository)
    paths = model["trigger_paths"]
    if (not isinstance(paths, list) or not paths or any(not isinstance(path, str) or not path
            or path.startswith(":") or PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts
            for path in paths)):
        raise ValueError("需要与根因证据一致的仓库相对触发路径")
    paths = [":(literal)" + path for path in paths]
    references = model["references"]
    matched = {}
    for version in versions:
        release = model["releases"].get(version)
        if not release:
            continue
        release_ref = baseline.text(release.get("source_ref"), "发行制品映射来源")
        revision = release.get("revision", "")
        if not baseline.SHA.fullmatch(revision):
            raise ValueError("发行制品映射需要完整源码 SHA")
        release_type = station_source.git(root, "cat-file", "-t", revision, check=False)
        if release_type.returncode or release_type.stdout.strip() != "commit":
            continue
        matches = {}
        for reference in references:
            anchor = reference.get("revision", "")
            status = reference.get("status")
            if not baseline.SHA.fullmatch(anchor) or status not in ("affected", "unaffected"):
                raise ValueError("触发路径参考需要完整 SHA 及已证实的判定")
            source = baseline.text(reference.get("source_ref"), "根因复现或源码证据")
            exists = station_source.git(root, "cat-file", "-t", anchor, check=False)
            if exists.returncode != 0 or exists.stdout.strip() != "commit":
                continue
            if any(station_source.git(root, "cat-file", "-e", anchor + ":" + path.removeprefix(":(literal)"),
                                      check=False).returncode != 0 for path in paths):
                continue
            same = station_source.git(root, "diff", "--quiet", "--no-ext-diff", "--no-textconv", revision, anchor,
                                      "--", *paths, check=False)
            if same.returncode == 0:
                matches[status] = "%s；%s；触发路径一致 %s / %s" % (release_ref, source, revision, anchor)
        if len(matches) == 1:
            status, source = next(iter(matches.items()))
            matched[version] = {"status": status, "source_ref": source}
    return matched


def plan(base, task, observed, document):
    previous = external_sync.load(base, task).get("repair_impact", {})
    handoff = repair_delivery.previous_line(task) or {}
    continued = not previous.get("customer_version_coverage") and handoff.get("customer_version_coverage")
    prior = continued or previous.get("customer_version_coverage", {})
    task_basis = baseline.digest(task.get("facts", {}).get("fix_plan"))
    unchanged_source = prior.get("inventory_url") == observed["inventory_url"]
    same_root = unchanged_source and (task_basis == prior.get("task_basis")
                                      or continued and document.get("basis_ref") == prior.get("basis_ref"))
    basis_ref = document.get("basis_ref") or (prior.get("basis_ref") if same_root else None)
    if basis_ref is not None:
        baseline.text(basis_ref, "当前缺陷根因或触发证据")
    contexts = observed["version_contexts"]
    old_contexts = prior.get("version_contexts", {}) if unchanged_source else {}
    reused = {version: row for version, row in prior.get("assessments", {}).items()
              if same_root and basis_ref and basis_ref == prior.get("basis_ref") and version in contexts
              and contexts[version] == old_contexts.get(version)
              and (row["status"] != "unresolved" or row.get("jira_id_pending") is True)}
    supplied = document.get("assessments", {})
    if not set(supplied) <= set(contexts):
        raise ValueError("本次影响判定包含清单以外的版本")
    model = document.get("release_evidence")
    if (supplied or model) and not basis_ref:
        raise ValueError("逐版结论须绑定当前缺陷根因证据")
    assessments = {version: ({"status": "affected", "source_ref": row["source_ref"]}
                             if row.get("jira_id_pending") is True else row)
                   for version, row in reused.items()}
    if model:
        candidates = set(contexts) - set(reused) - set(supplied)
        assessments.update(evidence_for_releases(base, task, model, sorted(candidates)))
    assessments.update(supplied)
    catalog = {}
    current = (document.get("snapshot") or {}).get("issue", {}).get("fields", {}).get("versions", [])
    for row in document.get("jira_versions", []) + current:
        if row.get("name") and not row.get("archived"):
            catalog.setdefault(row["name"], set()).update(repair_delivery.ids([row["id"]]))
    needs_analysis = []
    needs_jira_ids = []
    for version in observed["in_use_versions"]:
        row = assessments.get(version)
        if row is None or row.get("status") == "unresolved":
            needs_analysis.append(version)
            continue
        if row.get("status") not in ("affected", "unaffected"):
            raise ValueError("影响结论必须为 affected、unaffected 或 unresolved")
        baseline.text(row.get("source_ref"), "逐版证据来源")
        if row["status"] != "affected":
            continue
        ids = catalog.get(version)
        known = reused.get(version, {}).get("jira_version_id")
        if ids is not None and len(ids) == 1:
            assessments[version] = {"status": "affected", "source_ref": row["source_ref"],
                                    "jira_version_id": next(iter(ids))}
        elif known and ids is None:
            assessments[version] = dict(row, jira_version_id=known)
        else:
            needs_jira_ids.append(version)
            assessments[version] = {"status": "unresolved", "source_ref": row["source_ref"], "jira_id_pending": True}
    coverage = {key: value for key, value in observed.items() if key != "inventory_problems"}
    coverage.update(assessments=assessments, basis_ref=basis_ref, task_basis=task_basis)
    report = {"inventory_revision": observed["inventory_revision"], "versions": len(contexts),
              "inventory_problems": observed["inventory_problems"],
              "needs_analysis": needs_analysis, "needs_jira_version_ids": needs_jira_ids,
              "reused": len(set(reused) - set(supplied)),
              "new_versions": sorted(set(contexts) - set(old_contexts)),
              "changed_versions": sorted(version for version in contexts.keys() & old_contexts.keys()
                                         if contexts[version] != old_contexts[version])}
    return report, coverage


def write_plan(base, task, coverage, snapshot):
    baseline.text(snapshot.get("source_ref"), "Jira 读取来源")
    issue, fields, _ = jira_status.issue_from(snapshot, task["issue_key"])
    current = repair_delivery.field_ids(issue, task, "versions")
    expected = repair_delivery.ids(sorted({row["jira_version_id"] for row in coverage["assessments"].values()
                                           if row["status"] == "affected"}))
    retained = external_sync.load(base, task).get("repair_impact", {})
    needs_comment = retained.get("customer_version_coverage") != coverage
    lines = ["客户在用版本影响分析", "%s（修订 %s）" % (coverage["inventory_url"], coverage["inventory_revision"])]
    labels = {"affected": "受影响", "unaffected": "不受影响", "unresolved": "待核实"}
    for version in coverage["in_use_versions"]:
        row = coverage["assessments"].get(version, {"status": "unresolved"})
        label = "受影响，待核对 Jira 版本 ID" if row.get("jira_id_pending") is True else labels[row["status"]]
        lines.append("- %s · %s%s" % (version, label,
                                     " · " + row["source_ref"] if row.get("source_ref") else ""))
    if not coverage["inventory_complete"]:
        lines.append("清单读取或在用版本识别仍待补齐。")
    return {"affected_version_ids": sorted(expected), "add_version_ids": sorted(expected - current),
            "proposals": {"versions": [{"id": value} for value in sorted(expected | current)]} if expected - current else {},
            "comment": "\n".join(lines) if needs_comment else None, "before": fields["versions"]}


def read_inventory(url, path):
    return inventory(url, input_json(path) if path else sheet_read(url))


def ready_snapshot(snapshot, observed):
    return dict(snapshot, customer_version_inventory={
        "inventory_url": observed["inventory_url"], "inventory_revision": observed["inventory_revision"],
        "inventory_complete": observed["inventory_complete"],
    })


def require_write_plan(base, task):
    issue = task["issue_key"]
    grant, _ = engine.load_authorization_for_issue(base, issue)
    valid, _ = engine.check_authorization(grant, {"issue_key": issue, "branch_relevant": False}, engine.load_policy())
    if (not valid or grant.get("agentic_run_id") != task["run_id"]
            or grant.get("approved_plan_digest") != authorization.plan_digest(task, base)
            or grant.get("repositories") != authorization.repository_bindings(task.get("repositories", []))):
        raise ValueError("当前修复方案的授权缺失或已变化，先恢复原授权")


def run(args, base, task, url, document):
    command, issue, run_id = args.command, task["issue_key"], task["run_id"]
    if command in ("inventory", "plan", "ready"):
        try:
            observed = read_inventory(url, args.inventory_input)
        except (ValueError, OSError, KeyError, TypeError, csv.Error):
            if command != "ready":
                raise
            observed = {"inventory_url": url, "inventory_revision": None, "inventory_complete": False}
        if command == "inventory":
            return observed, 0
        if command == "ready":
            snapshot = ready_snapshot(document, observed)
            result = pr_ready.check_snapshot(base, issue, snapshot)
            result["customer_version_inventory"] = snapshot["customer_version_inventory"]
            return result, 0 if result["ready"] else 3
        report, coverage = plan(base, task, observed, document)
        material = {"issue_key": issue, "run_id": run_id, "coverage": coverage}
        if document.get("snapshot"):
            proposed = write_plan(base, task, coverage, document["snapshot"])
            report.update(add_versions=len(proposed["add_version_ids"]), publish_comment=proposed["comment"] is not None)
            material["jira"] = proposed
        jira_collect.require_safe(project_rules.load_admission(station=base), material, "影响版本材料")
        with task_store.task_run_lock(base, issue):
            current = task_store.check_expected_run(base, issue, run_id)
            task_store.require_development(base, current)
            if current["_revision"] != task["_revision"]:
                raise ValueError("工位已变化，请重算本轮影响版本")
            path = task_store.interaction_path(base, issue, run_id, "affected-versions-plan.json", create=True)
            task_store._write_json_atomic(path, material)
        return dict(report, plan=str(path), plan_digest=baseline.digest(material)), 0

    with task_store.task_run_lock(base, issue, ownership=command != "readback-fields"):
        task = task_store.check_expected_run(base, issue, run_id)
        if command == "readback-fields":
            record = jira_status.load_state(base, task).get("field_writes", {}).get(document["operation_id"], {})
            if set(record.get("fields", {})) != {"versions"}:
                raise ValueError("原字段操作未绑定 Jira 影响版本")
            return jira_collect.readback_fields(base, task, document), 0
        task_store.require_development(base, task)
        current_path = task_store.interaction_path(base, issue, run_id, "affected-versions-plan.json")
        if args.plan and Path(args.plan).resolve() != current_path:
            raise ValueError("影响版本材料须来自当前 run 的 plan")
        material = input_json(current_path)
        if args.plan_digest != baseline.digest(material):
            raise ValueError("影响版本材料已变化，请使用最新 plan 摘要")
        coverage = material["coverage"]
        if (material["issue_key"] != issue or material["run_id"] != run_id or coverage["inventory_url"] != url
                or coverage["task_basis"] != baseline.digest(task.get("facts", {}).get("fix_plan"))):
            raise ValueError("版本材料与任务、清单或修复方案不一致，请重算")
        snapshot = document["snapshot"]
        proposed = write_plan(base, task, coverage, snapshot)
        if command == "prepare":
            if task["stage"] not in ("implementation", "pr_review", "ci_validation"):
                raise ValueError("方案授权生效并进入实施后才可准备 Jira 回写")
            pending = external_sync.impact_action(base, task)
            if pending.get("status") == "unknown":
                return pending, 3
            if not proposed["proposals"]:
                return {"status": "unchanged", "native_request": None, "comment": proposed["comment"]}, 0
            require_write_plan(base, task)
            fields = proposed["proposals"]
            digest = baseline.digest([run_id, proposed["before"], fields])
            key = document.get("operation_id") or "affected-versions-" + digest[:24]
            result = jira_collect.record_field_write(base, task, "transition", key, fields,
                {"versions": proposed["before"]}, {"versions": digest}, snapshot["source_ref"])
            return dict(result, comment=proposed["comment"]), 0
        if any("versions" in row["fields"] for row in jira_status.pending_field_writes(base, task)):
            raise ValueError("先用 readback-fields 核对原 Jira 字段操作")
        prior = external_sync.load(base, task).get("repair_impact", {})
        summary = document.get("summary_ref") or (prior.get("summary_ref") if proposed["comment"] is None else None)
        payload = {"issue": snapshot["issue"], "source_ref": snapshot["source_ref"], "summary_ref": summary,
                   "affected_version_ids": proposed["affected_version_ids"], "customer_version_coverage": coverage,
                   "no_affected_version_reason": "在当前清单和已核验证据中暂无已证实受影响的 Jira 版本"}
        record = repair_delivery.impact_receipt(task, payload)
        return external_sync.save_receipt(base, task, "repair_impact", record), 0


def input_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8")) if path else {}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("inventory", "plan", "prepare", "readback-fields", "readback", "ready"))
    parser.add_argument("--dir", default=".")
    parser.add_argument("--issue-key", required=True)
    parser.add_argument("--expected-run-id", required=True)
    parser.add_argument("--input")
    parser.add_argument("--inventory-input", help="同一清单的原生 CSV 读取 JSON；缺省使用飞书 CLI")
    parser.add_argument("--plan", help="plan 返回的当前 run 材料路径")
    parser.add_argument("--plan-digest", help="prepare 或 readback 消费的 plan 摘要")
    args = parser.parse_args()
    try:
        base, issue = args.dir, args.issue_key
        task = task_store.check_expected_run(base, issue, args.expected_run_id)
        url = (quality.config(base, task) or {}).get("pr_ready", {}).get("customer_version_inventory")
        if task_store.station_project(base) != "tapdata" or task["task_class"] != "defect_fix" or not url:
            raise ValueError("当前任务未配置 TapData 客户版本清单")
        document = input_json(args.input)
        result, exit_code = run(args, base, task, url, document)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return exit_code
    except (ValueError, OSError, KeyError, TypeError, csv.Error) as error:
        print("影响版本处理失败：%s" % error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

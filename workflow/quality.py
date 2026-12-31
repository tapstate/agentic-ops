#!/usr/bin/env python3
"""质量检查记录：原始执行、用户选择及处置分别保存，不执行测试或外部写入。

status 输出当前摘要和各确认对象 digest；apply 从 --input JSON 读取单个契约操作。
所有写入要求 --expected-run-id 和 --expected-revision，复用任务锁并原子追加日志。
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
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from workflow import project_rules, quality_contract, task_store  # noqa: E402
from workflow.git_environment import git_environment
from workflow.file_digest import sha256_file

EVIDENCE_VERSION = 10


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode()).hexdigest()


def config(base, task=None):
    root, project = project_rules.station_context(base)
    project_dir = project_rules.project_root(root, project)
    profile = None
    if task is not None:
        spec = project_rules.load_admission(root=root, project=project)
        cls = project_rules.class_spec(spec, task["task_class"])
        profile = cls.get("quality_profile")
        if "quality_profile" in cls and profile is None:
            raise ValueError("quality_profile 不能声明为空")
    if profile is not None and (not isinstance(profile, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*\.json", profile)):
        raise ValueError("quality_profile 必须是当前 Project 内的 lowercase-kebab-case JSON 文件名")
    path = project_dir / (profile or "quality.json")
    if path.resolve().parent != project_dir.resolve():
        raise ValueError("质量配置不能指向当前 Project 之外")
    if not path.exists():
        if profile is not None:
            raise ValueError("任务声明的质量配置缺失：%s" % profile)
        return None
    try:
        result = project_rules.read_json_object(path)
        parent = result.pop("extends", None)
        if parent is not None:
            if not isinstance(parent, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*\.json", parent):
                raise ValueError("质量基础配置必须是项目内 JSON 文件名")
            parent_path = project_dir / parent
            if parent_path.resolve().parent != project_dir.resolve() or parent_path == path:
                raise ValueError("质量基础配置越界或循环")
            inherited = project_rules.read_json_object(parent_path)
            if "extends" in inherited:
                raise ValueError("质量配置只允许一层复用")
            result = {**inherited, **result}
        if result.get("schema_version") != 1:
            raise ValueError("不支持的质量配置版本")
        change_only = result.get("change_only_verification", [])
        if type(result.get("allow_no_source_change_plan", False)) is not bool:
            raise ValueError("allow_no_source_change_plan 必须为布尔值")
        if (not isinstance(change_only, list) or not set(change_only) <= {"source_sync", "ci"}
                or type(result.get("change_only_pr", False)) is not bool):
            raise ValueError("无源码变化仅允许省略来源合并、CI 和 PR，本地验证及审查仍须保留")
        if result.get("publication_mode", "deferred-summary") not in ("checkpoint", "collaboration", "deferred-summary"):
            raise ValueError("publication_mode 只支持 collaboration、checkpoint 或历史 deferred-summary")
        ids = [c["id"] for c in result["checkpoints"]]
        if not ids or len(ids) != len(set(ids)) or result["selection_checkpoint"] not in ids:
            raise ValueError("质量检查点配置无效")
        if "checkpoint" in (result.get("tests_passed") or {}):
            from workflow import jira_tests
            checkpoint = jira_tests.acceptance_checkpoint(result)
            commit_point = result.get("commit_evidence_checkpoint")
            if (not isinstance(checkpoint, str) or checkpoint not in ids or commit_point not in ids
                    or ids.index(checkpoint) < ids.index(commit_point)
                    or result["checkpoints"][ids.index(checkpoint)]["timing"] != "after_fix"):
                raise ValueError("关联测试验收检查点必须是已登记且不早于完整提交证据检查点的 after_fix 检查点")
        for method in result["methods"].values():
            worktree_origins(method)
        from workflow import verification
        requirements = result.get("verification_checkpoints", {})
        if not isinstance(requirements, dict) or not set(requirements) <= set(ids):
            raise ValueError("验证检查点配置无效")
        for kinds in list(requirements.values()) + [result.get("pr_ready", {}).get("required_verification", [])]:
            if not isinstance(kinds, list) or any(not isinstance(k, str) or k not in verification.KINDS for k in kinds):
                raise ValueError("验证材料种类配置无效")
        if "verification_plan" in result:
            declaration = result["verification_plan"]
            if (not isinstance(declaration, dict)
                    or set(declaration) - {"case_coverage"} != {"fact_key", "field", "method", "kinds", "schema"}
                    or declaration.get("fact_key") not in result.get("plan_fact_keys", [])
                    or not isinstance(declaration.get("field"), str) or not declaration["field"].strip()
                    or not isinstance(declaration.get("method"), str) or declaration["method"] not in result["methods"]
                    or not isinstance(declaration.get("kinds"), list) or not declaration["kinds"]
                    or any(k not in ("local", "ci") for k in declaration["kinds"])
                    or not isinstance(declaration.get("schema"), dict)):
                raise ValueError("验证方案配置无效")
            if "case_coverage" in declaration:
                from workflow import test_coverage
                test_coverage.validate_config(declaration["case_coverage"])
        if profile is not None:
            validate_task_profile(result, task)
            required = {f["key"] for f in cls.get("required_facts", [])}
            if not required.issubset(result["intake_fact_keys"]):
                raise ValueError("接管确认必须绑定准入要求的全部事实")
            known = project_rules.known_fact_keys(spec, task["task_class"])
            if any(k not in known for k in result["plan_fact_keys"]):
                raise ValueError("方案事实必须先在 Project 准入配置中声明")
        result["jira"]["site"] = project_rules.load_profile(root=root, project=project)["jira"]["site"]
    except (OSError, KeyError, TypeError, AttributeError) as error:
        raise ValueError("质量配置无法读取或结构无效：%s" % path.name) from error
    return result


def worktree_origins(method):
    """项目声明工作区证据来源；缺省仅保留旧事件的 Maven 回放语义。"""
    if "worktree_origins" not in method:
        return [origin for origin in method.get("origins", []) if origin == "local_maven"]
    origins = method["worktree_origins"]
    if (not isinstance(origins, list)
            or any(not isinstance(origin, str) or not origin.strip() for origin in origins)
            or len(set(origins)) != len(origins)
            or not set(origins).issubset(method.get("origins", []))):
        raise ValueError("worktree_origins 必须是 origins 的无重复非空字符串子集")
    return origins


def validate_task_profile(rules, task):
    """显式任务配置使用现有检查点合同；不引入表达式或任务编排。"""
    classes = rules.get("task_classes")
    if not isinstance(classes, list) or task["task_class"] not in classes:
        raise ValueError("任务质量配置未启用当前任务类型")
    points = {p["id"]: p for p in rules["checkpoints"]}
    selected = rules["selection_checkpoint"]
    intake = rules["checkpoints"][0]["id"]
    before = rules.get("stage_checkpoints", {}).get("implementation", [])
    if (selected == intake or not {intake, selected}.issubset(before)):
        raise ValueError("任务质量配置必须在实施前检查接管与方案确认")
    for key in (intake, selected):
        if points[key].get("confirmation", "user") != "user":
            raise ValueError("接管与方案检查必须保留人工决定")
    for keys in rules.get("stage_checkpoints", {}).values():
        if not isinstance(keys, list) or any(k not in points for k in keys):
            raise ValueError("阶段引用了无效质量检查点")
    for stage in ("pr_review", "ci_validation", "completed"):
        if not rules.get("stage_checkpoints", {}).get(stage):
            raise ValueError("任务质量配置缺少 %s 的必要检查" % stage)
    for name in ("intake_fact_keys", "plan_fact_keys"):
        keys = rules.get(name)
        if not isinstance(keys, list) or not keys or any(not isinstance(k, str) or not k for k in keys):
            raise ValueError("任务质量配置缺少有效的 %s" % name)
    contract = rules.get("plan_contract")
    if contract is not None or not rules.get("structured_fix_plan"):
        if (not isinstance(contract, dict) or not {"fact_key", "required_fields"} <= set(contract) or set(contract) - {"fact_key", "required_fields", "review"}
                or contract.get("fact_key") not in rules["plan_fact_keys"]
                or not isinstance(contract.get("required_fields"), list) or not contract["required_fields"]
                or any(not isinstance(k, str) or not k for k in contract["required_fields"])):
            raise ValueError("任务质量配置必须声明有效 plan_contract")
        if "review" in contract:
            review = contract["review"]
            if not isinstance(review, dict) or set(review) - {"environment_version"} != {"sections", "nonempty", "coverage", "repository_sections", "dependencies", "decision_sections", "references"} or not isinstance(review["sections"], dict) or not review["sections"]:
                raise ValueError("方案 review 配置无效")
            version = review.get('environment_version', 1)
            if type(version) is not int or version not in (1, 2):
                raise ValueError('环境依赖契约版本无效')


def plan_problems(model, rules, ctx):
    contract = rules.get("plan_contract")
    from workflow import verification
    problems = structured_plan_problems(model, rules, ctx) + verification.plan_problems(rules, ctx)
    if contract is not None:
        from workflow import plan_review
        plan = ctx["facts"].get(contract["fact_key"])
        if not isinstance(plan, dict):
            return problems + ["方案事实 %s 必须是 JSON 对象" % contract["fact_key"]]
        for key in contract["required_fields"]:
            if key == 'changes' and plan_review.no_source_change_plan(plan, rules, ctx):
                continue
            value = plan.get(key)
            if not isinstance(value, (str, list, dict)) or not value or (isinstance(value, str) and not value.strip()):
                problems.append("方案 %s.%s 缺失或为空" % (contract["fact_key"], key))
        if contract.get("review"):
            from workflow import plan_review
            problems += plan_review.problems(plan, contract["review"], ctx, model, rules)
    return problems


def enabled(task, rules):
    return bool(rules and task["task_class"] in rules["task_classes"])


def state_path(base, task):
    return task_store.task_directory(base, task["issue_key"]) / ("quality-%s.json" % digest(task["run_id"])[:24])


def load(base, task):
    path = state_path(base, task)
    if not path.exists():
        return {"schema_version": 1, "issue_key": task["issue_key"], "run_id": task["run_id"],
                "revision": 0, "events": []}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        quality_contract.validate(state, "quality-state.schema.json")
        if state["issue_key"] != task["issue_key"] or state["run_id"] != task["run_id"]:
            raise ValueError("质量日志任务/run 不匹配")
        if state["revision"] != len(state["events"]):
            raise ValueError("质量日志 revision 与事件数不一致")
        replay(state)
        return state
    except (KeyError, TypeError, OSError, ValueError) as error:
        raise ValueError("质量日志损坏或不兼容，保留现场并人工恢复：%s" % error) from error


def git_revision(path):
    """只读工作目录指纹；只保存哈希，绝不把文件或 diff 内容写入质量证据。"""
    def git(*args):
        p = subprocess.run(["git", "--no-optional-locks", "-C", str(path), *args], capture_output=True, timeout=30, env=git_environment(read_only=True))
        if p.returncode:
            raise ValueError("无法核对质量记录所对应的本地代码")
        return p.stdout
    head = git("rev-parse", "HEAD").decode().strip()
    diff = git("diff", "HEAD", "--binary", "--no-ext-diff", "--no-textconv")
    untracked = git("ls-files", "--others", "--exclude-standard", "-z")
    h = hashlib.sha256(b"agenticops-worktree-v3\0" + hashlib.sha256(diff).digest())
    for name in sorted(untracked.split(b"\0")):
        if not name:
            continue
        file = Path(path) / os.fsdecode(name)
        h.update(len(name).to_bytes(8, "big"))
        h.update(name)
        if file.is_symlink():
            h.update(b"symlink\0")
            h.update(hashlib.sha256(os.fsencode(os.readlink(file))).digest())
        else:
            h.update(b"file-x\0" if file.stat().st_mode & 0o111 else b"file--\0")
            h.update(bytes.fromhex(sha256_file(file)))
    return head if not diff and not untracked else head + ":worktree:" + h.hexdigest()


def context(base, task):
    from workflow import ci, failures, jira_tests
    ci_states = ci.current_states(base, task)
    repos = {}
    cleanup_artifacts = {}
    for repo in task.get("repositories", []):
        entry = {k: repo.get(k) for k in ("repository", "base_branch", "work_branch", "base_sha",
                  "catalog_digest", "approved_scope", "verification_method")}
        wt = repo.get("worktree") or {}
        # cleanup removes a worktree after validation; the source revision remains in the item.
        if wt.get("status") == "prepared":
            from workflow.station_source import repository_path
            try:
                entry["live_revision"] = git_revision(repository_path(base, repo["repository"]))
            except (ValueError, OSError, subprocess.TimeoutExpired):
                # 明确的非版本值使版本绑定失败，但不拖死无依赖的 Q1/回执记录。
                entry["live_revision"] = "unavailable"
        elif wt.get("status") == "removed" and wt.get("final_revision"):
            entry["live_revision"] = wt["final_revision"]
            cleanup_artifacts.update(wt.get("verified_artifacts", {}))
        repos[repo["repository"]] = entry
        entry["ci_digest"] = digest(sorted(
            [ci.confirmation_state(s) for s in ci_states if s["repository"] == repo["repository"]],
            key=lambda value: json.dumps(value, sort_keys=True)))
    result = {"issue_key": task["issue_key"], "run_id": task["run_id"], "facts": task.get("facts", {}),
            "replan_items": task.get("replan", {}).get("item_revisions", {}),
            "failures": failures.load(base, task)[1],
            "cleanup_artifacts": cleanup_artifacts,
            "repositories": repos,
            "missing_facts": [f["key"] for f in project_rules.missing_required(
                project_rules.load_admission(station=base), task["task_class"], task.get("facts", {}))]}
    state = load(base, task)
    withdrawn = task_store.withdrawn_repositories(task)
    if withdrawn:
        result["withdrawn_repositories"] = sorted(withdrawn)
        result["failures"] = {key: failure for key, failure in result["failures"].items()
                              if failure["repository"] not in withdrawn}
        replans = [(event, event.get("request", {}).get("impact", {}))
                   for event in task["history"] if event.get("event") == "replan"]
        scoped_items = {key for event, impact in replans if event.get("withdrawn")
                        for key in set(impact.get("items", ())) | impact.get("cross_repository_checks", {}).keys()}
        scoped_items &= result["replan_items"].keys()
        if scoped_items:
            result["execution_scope_revisions"] = {key: result["replan_items"][key] for key in sorted(scoped_items)}
            boundaries = {}
            for event, impact in replans:
                affected = scoped_items & (set(impact.get("items", ())) | impact.get("cross_repository_checks", {}).keys())
                if not affected:
                    continue
                boundary = task_store.replan_evidence_boundary(event)
                if boundary is not None or event.get("evidence_boundary_pending"):
                    boundaries.update(dict.fromkeys(affected, boundary))
            if boundaries:
                result["execution_scope_boundaries"] = boundaries
    withdrawn_tests, status_boundaries = jira_tests.withdrawal_test_scope(base, task, state)
    keys = sorted({key for items in withdrawn_tests.values() for key in items})
    if keys:
        result["withdrawn_test_keys"] = keys
    if status_boundaries:
        result["jira_test_status_boundaries"] = status_boundaries

    dependencies = task_store.active_item_dependencies(task)
    if dependencies:
        result["item_dependency_revisions"] = {
            key: {name: repos.get(name, {}).get("live_revision") for name in names}
            for key, names in dependencies.items()
        }

    assessment = replay(state).get("jira_assessment")
    if assessment is not None:
        result["jira_assessment"] = assessment
    return result


def plan_digest(item, rules, ctx):
    repo = dict(ctx["repositories"].get(item["plan"]["repository"], {}))
    repo.pop("live_revision", None)
    repo.pop("ci_digest", None)
    repo.pop("source_path", None)
    plan = selection_plan(item["plan"], rules)
    payload = [plan, item["plan_version"], rules, repo]
    if ctx.get("replan_items", {}).get(item["plan"]["id"]):
        payload.append(ctx["replan_items"][item["plan"]["id"]])
    return digest(payload)


def selection_plan(plan, rules):
    plan = dict(plan)
    if rules.get("contract_revision", 1) >= 2 and plan["timing"] == "after_fix":
        plan.pop("target_revision", None)
    # proposed 是 Q2 已确认的创建/关联意图；真实 Jira Test key/version 只能在
    # Q4 创建后回读，不能让未来事实反向使 Q2 选择失效。
    if rules.get("contract_revision", 1) >= 3 and plan["timing"] == "after_fix" and plan["case_status"] == "proposed":
        plan.pop("case_ref", None)
        plan.pop("case_version", None)
    return plan


def exact_commit(revision):
    return bool(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision))


def exact_worktree(revision):
    return bool(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?:worktree:[0-9a-f]{64}", revision))


def item_digest(item, rules, ctx):
    runtime_keys = ("live_revision", "ci_digest") if item["plan"]["timing"] == "after_fix" else ()
    value = [plan_digest(item, rules, ctx), item["executions"],
                   {k: ctx["repositories"].get(item["plan"]["repository"], {}).get(k)
                    for k in runtime_keys}]
    if rules.get("contract_revision", 1) >= 2:
        value.append(item["plan"]["target_revision"])
    dependencies = ctx.get("item_dependency_revisions", {}).get(item["plan"]["id"])
    if dependencies is not None and runtime_keys:
        value.append(dependencies)
    return digest(value)


def execution_in_scope(execution, item_id, ctx, *, received_at=None):
    boundaries = ctx.get("execution_scope_boundaries", {})
    version = ctx.get("execution_evidence_version", EVIDENCE_VERSION)
    if item_id not in boundaries or version < 5:
        return True
    try:
        observed = datetime.fromisoformat(execution["observed_at"])
        effective = datetime.fromisoformat(boundaries[item_id])
        if version < 9:
            return effective < observed
        executed = datetime.fromisoformat(execution.get("executed_at"))
        return effective < executed <= observed and (received_at is None or observed <= received_at)
    except (TypeError, ValueError):
        return False


def applicable_executions(plan, executions, ctx):
    keys = ("case_ref", "case_version", "method", "repository", "target_revision")
    dependencies = ctx.get("item_dependency_revisions", {}).get(plan["id"])
    scope = ctx.get("execution_scope_revisions", {}).get(plan["id"])
    version = ctx.get("execution_evidence_version", EVIDENCE_VERSION)
    if version >= 10 and scope is not None and dependencies is None:
        dependencies = {}
    withdrawn = set(ctx.get("withdrawn_repositories", ())) if version >= 10 else set()
    default_dependencies = None if version == 1 else {}
    return [entry for entry in executions if all(entry[k] == plan[k] for k in keys)
            and not withdrawn.intersection(entry.get("dependency_revisions", {}))
            and (dependencies is None or entry.get("dependency_revisions", default_dependencies) == dependencies)
            and (scope is None or (entry.get("scope_revision") == scope
                                   and execution_in_scope(entry, plan["id"], ctx)))]


def evidence_context_facts(ctx):
    """重放版本选择渲染与证据规则，本身不改变原有事实摘要。"""
    return {key: value for key, value in ctx.items()
            if key not in ("execution_evidence_version", "execution_scope_boundaries", "jira_test_status_boundaries")}


def is_valid(record, expected):
    return bool(record and record["digest"] == expected)


def item_view(item, rules, ctx):
    pd, ed = plan_digest(item, rules, ctx), item_digest(item, rules, ctx)
    selected = is_valid(item["selection"], pd)
    decided = selected and is_valid(item["decision"], ed)
    version = ctx.get("execution_evidence_version", EVIDENCE_VERSION)
    check_scope = (version >= 5 and item["plan"]["id"] in ctx.get("execution_scope_boundaries", {})
                   or version >= 10 and ctx.get("withdrawn_repositories"))
    if decided and item["decision"]["decision"]["outcome"] == "accept" and check_scope:
        accepted = item["decision"]["decision"].get("evidence_id")
        decided = any(row["id"] == accepted for row in applicable_executions(item["plan"], item["executions"], ctx))
    from workflow import jira_tests
    result = {"plan": item["plan"], "plan_digest": pd, "digest": ed, "selected": selected,
              "decision_valid": decided, "decision": item["decision"], "executions": item["executions"]}
    assessment = jira_tests.item_assessment(item["plan"], rules, ctx)
    dependencies = ctx.get("item_dependency_revisions", {}).get(item["plan"]["id"])
    independent = dependencies is None or (dependencies == {} and ctx.get("execution_evidence_version", 4) >= 4)
    if assessment is not None and independent:
        result["jira_status"] = assessment
        result["evidence_gap"] = "本地历史报告不证明当前代码；Jira 状态接纳不新增或改写执行事实。"
    return result


def item_accepted(view, outcomes=("accept", "not_applicable", "observed")):
    if "jira_status" in view:
        return view["selected"] and view["jira_status"]["passed"]
    decision = (view.get("decision") or {}).get("decision", {})
    return view.get("decision_valid") and decision.get("outcome") in outcomes


def automatic_checkpoint_problems(model, checkpoint, rules, ctx, *, check_artifacts=True):
    """Q3 是已授权执行的事实记录，不把它伪装成第二次用户验收。"""
    point = next(c for c in rules["checkpoints"] if c["id"] == checkpoint)
    if point.get("confirmation") != "automatic":
        return ["检查点 %s 不允许自动记录" % checkpoint]
    views = {key: item_view(item, rules, ctx) for key, item in model["items"].items()}
    after_fix = {key: view for key, view in views.items() if view["plan"]["timing"] == "after_fix"}
    if not after_fix:
        return ["首轮验证没有已定义的修复后检查项，不能自动推进"]
    from workflow import verification
    problems = source_revision_problems(ctx)
    problems += verification.problems(model, ctx, rules.get("verification_checkpoints", {}).get(checkpoint, []), rules, check_artifacts=check_artifacts)
    for key, view in after_fix.items():
        plan = view["plan"]
        if not view["selected"]:
            problems.append("%s 的验收方式尚未经 Q2 确认" % key)
            continue
        if "jira_status" in view:
            if not view["jira_status"]["passed"]:
                problems.append("%s 需要当前代码下的关联 Jira 通过状态回读" % key)
            continue
        if not exact_commit(plan["target_revision"]):
            problems.append("%s 尚未绑定最终完整提交 SHA" % key)
            continue
        live = ctx["repositories"][plan["repository"]].get("live_revision")
        if check_artifacts and live and live != plan["target_revision"]:
            problems.append("%s 的首轮执行证据与当前源码版本不一致" % key)
            continue
        executions = applicable_executions(plan, view["executions"], ctx)
        if not executions:
            problems.append("%s 尚无当前提交上的首轮执行证据" % key)
        elif executions[-1]["raw_result"] != plan["expected_result"]:
            problems.append("%s 的首轮结果为 %s，未满足预期 %s" %
                            (key, executions[-1]["raw_result"], plan["expected_result"]))
    return problems


def automatic_checkpoint_digest(model, checkpoint, rules, ctx, *, check_artifacts=True):
    # ``checkpoint_view(..., checking_automatic=True)`` deliberately omits the
    # automatic record's validity check so this digest has no recursion.
    base = checkpoint_view(model, checkpoint, rules, ctx, checking_automatic=True, check_artifacts=check_artifacts)["digest"]
    after_fix = {key: item_digest(item, rules, ctx) for key, item in model["items"].items()
                 if item["plan"]["timing"] == "after_fix"}
    return digest({"checkpoint": checkpoint, "base": base, "after_fix": after_fix})


def checkpoint_outcome(view):
    if view.get("mode") == "jira_status":
        return "accept" if view.get("reviewed") else None
    if view.get("mode") == "automatic":
        return "observed"
    return ((view.get("decision") or {}).get("decision") or {}).get("outcome")


def structured_plan_problems(model, rules, ctx):
    """Q2 只接受能区分事实、假设、缺失输入与 Test 关联意图的方案。"""
    if not rules.get("structured_fix_plan"):
        return []
    plan = ctx["facts"].get("fix_plan")
    if not isinstance(plan, dict) or plan.get("format") != "structured-v1":
        return ["fix_plan 必须是 format=structured-v1 的 JSON 对象；请区分问题、证据、假设、缺失输入、修改、风险、回滚和 Test 关联意图"]
    problems = []
    for key in ("problem_statements", "evidence", "hypotheses", "blocking_inputs", "changes", "risks", "test_links"):
        if not isinstance(plan.get(key), list):
            problems.append("fix_plan.%s 必须是数组" % key)
    if not isinstance(plan.get("rollback"), str) or not plan["rollback"].strip():
        problems.append("fix_plan.rollback 必须说明可执行回滚方式")
    if problems:
        return problems
    statements = {item.get("id") for item in plan["problem_statements"]
                  if isinstance(item, dict) and item.get("id") and item.get("text") and item.get("source_ref")}
    if not statements:
        problems.append("fix_plan.problem_statements 必须列出当前缺陷的每个问题现象及来源")
    evidence = {item.get("id") for item in plan["evidence"]
                if isinstance(item, dict) and item.get("id") and item.get("source_ref") and item.get("observation")}
    if plan["blocking_inputs"]:
        requests = [str(item.get("request") or "未说明索取材料") for item in plan["blocking_inputs"] if isinstance(item, dict)]
        problems.append("方案仍缺关键输入：" + "；".join(requests or ["请说明缺失材料"] ))
    confirmed, confirmed_ids = set(), set()
    for item in plan["hypotheses"]:
        if not isinstance(item, dict) or not item.get("id") or not isinstance(item.get("explains"), list) or not item.get("falsifier"):
            problems.append("每个根因假设必须包含 id、explains 和 falsifier")
            continue
        if item.get("status") == "confirmed":
            refs = item.get("evidence_ids")
            if not isinstance(refs, list) or not refs or not set(refs) <= evidence:
                problems.append("已确认根因 %s 缺少可回查证据" % item["id"])
            else:
                confirmed_ids.add(item["id"])
                confirmed.update(item["explains"])
    missing = statements - confirmed
    if missing:
        problems.append("以下问题现象尚无已证实根因或明确分流：%s" % "、".join(sorted(missing)))
    for change in plan["changes"]:
        ids = change.get("hypothesis_ids") if isinstance(change, dict) else None
        if not isinstance(change, dict) or not change.get("scope") or not isinstance(ids, list) or not ids or not set(ids) <= confirmed_ids:
            problems.append("每个实施修改必须有范围并引用至少一个已证实根因")
    selected = {key: item_view(item, rules, ctx) for key, item in model["items"].items()}
    links = {item.get("item_id"): item for item in plan["test_links"] if isinstance(item, dict) and item.get("item_id")}
    for item_id, view in selected.items():
        if view["plan"]["timing"] != "after_fix" or not view["selected"]:
            continue
        link = links.get(item_id)
        if not link or link.get("case_status") != view["plan"]["case_status"]:
            problems.append("验收项 %s 缺少与 case_status 一致的 Test 关联意图" % item_id)
        elif link["case_status"] == "existing" and not link.get("source_ref"):
            problems.append("验收项 %s 复用既有 Test 时必须提供 Jira 回读来源" % item_id)
        elif link["case_status"] == "proposed" and not link.get("owner"):
            problems.append("验收项 %s 计划创建 Test 时必须明确创建责任人" % item_id)
        if view["plan"]["case_status"] == "proposed" and not view["plan"].get("steps"):
            problems.append("计划创建的验收项 %s 必须提供可执行 steps" % item_id)
    return problems


def source_revision_problems(ctx):
    if any(repo.get('live_revision') == 'unavailable' for repo in ctx['repositories'].values()):
        return ['源码版本核验不可用；恢复工位源码/Git 后重试，Q1 和既有评论回读可继续']
    return []


def checkpoint_view(model, checkpoint, rules, ctx, checking_automatic=False, *, check_artifacts=True):
    ids = [c["id"] for c in rules["checkpoints"]]
    if checkpoint not in ids:
        raise ValueError("未知检查点")
    index = ids.index(checkpoint)
    configured_automatic = rules["checkpoints"][index].get("confirmation") == "automatic"
    views = {k: item_view(v, rules, ctx) for k, v in model["items"].items()}
    due = {k: v for k, v in views.items() if ids.index(v["plan"]["checkpoint"]) <= index}
    problems = []
    for key, view in due.items():
        if "jira_status" in view:
            if not item_accepted(view):
                problems.append("%s 关联 Jira 状态未满足" % key)
        elif (not view["decision_valid"] and not
              (configured_automatic and view["plan"]["timing"] == "after_fix")):
            problems.append("%s 尚无有效处置" % key)
        elif view["decision_valid"] and view["decision"]["decision"]["outcome"] == "rework":
            problems.append("%s 用户要求补测/返工" % key)
    if index >= ids.index(rules["selection_checkpoint"]):
        problems += source_revision_problems(ctx)
        problems += ["%s 方案待用户选择" % k for k, v in views.items() if not v["selected"]]
        problems += ["方案事实 %s 尚未记录；请补齐项目要求的方案内容" % k
                     for k in rules.get("plan_fact_keys", []) if not ctx["facts"].get(k)]
        if checkpoint == rules["selection_checkpoint"]:
            problems += plan_problems(model, rules, ctx)
    snapshot = {"checkpoint": checkpoint, "items": views, "due": list(due),
                "not_due": [k for k in views if k not in due], "context": evidence_context_facts(ctx), "rules": rules}
    if rules.get("contract_revision", 1) >= 2:
        scoped = copy.deepcopy(snapshot["context"])
        scoped.pop("failures", None)
        scoped.pop("cleanup_artifacts", None)
        scoped.pop("replan_items", None)
        scoped.pop("jira_assessment", None)
        if ctx.get("execution_evidence_version", 8) >= 8 and index <= ids.index(rules["selection_checkpoint"]):
            scoped.pop("execution_scope_revisions", None)
            scoped.pop("withdrawn_test_keys", None)
        fact_keys = rules["intake_fact_keys"] + (rules.get("plan_fact_keys", []) if index else [])
        scoped["facts"] = {k: v for k, v in ctx["facts"].items() if k in fact_keys}
        for repo in scoped["repositories"].values():
            repo.pop("live_revision", None)
            repo.pop("ci_digest", None)
            repo.pop("source_path", None)
        # Intake never depends on future test plans. Plan review includes their selection,
        # but not their future execution results, revisions, CI or acceptance decisions.
        future = {} if index == 0 else {
            k: {"plan_digest": v["plan_digest"], "selected": v["selected"]}
            for k, v in views.items() if k not in due}
        snapshot.update(context=scoped, items=dict(future, **due))
        if index == 0:
            snapshot["not_due"] = []
    from workflow import verification
    requirements = rules.get("verification_checkpoints", {}).get(checkpoint, [])
    problems.extend(verification.problems(model, ctx, requirements, rules, check_artifacts=check_artifacts))
    from workflow import it_manual
    policy = it_manual.config(rules)
    if policy and (checkpoint == rules['selection_checkpoint'] or index >= ids.index(policy['acceptance_checkpoint'])):
        problems.extend(it_manual.closure_problems(model, ctx, rules,
                        planning=checkpoint == rules['selection_checkpoint']))
    if requirements:
        snapshot["verification"] = {repo: {kind: entries.get(kind) for kind in requirements}
                                    for repo, entries in model.get("verification", {}).items()}
        snapshot["failures"] = ctx.get("failures", {})
    record = model["checkpoints"].get(checkpoint)
    result = {"digest": digest(snapshot), "due": list(due), "not_due": snapshot["not_due"],
              "problems": problems, "decision": record, "mode": "automatic" if configured_automatic else "user"}
    if configured_automatic and not checking_automatic:
        result["automatic_digest"] = automatic_checkpoint_digest(model, checkpoint, rules, ctx, check_artifacts=check_artifacts)
        result["problems"] += automatic_checkpoint_problems(model, checkpoint, rules, ctx, check_artifacts=check_artifacts)
        recorded_digest = (record or {}).get("digest")
        current_digest = result["automatic_digest"]
        if recorded_digest and recorded_digest != current_digest:
            # 回放时从原事件推导记录当时的逐项决定，排除后续验收决定；
            # 不改变写入和历史事件使用的摘要。
            at_observation = copy.deepcopy(model)
            decisions = model.get("_automatic_decisions", {}).get(checkpoint, {})
            for key, view in due.items():
                if view["plan"]["timing"] == "after_fix":
                    at_observation["items"][key]["decision"] = copy.deepcopy(decisions.get(key))
            current_digest = automatic_checkpoint_digest(at_observation, checkpoint, rules, ctx, check_artifacts=check_artifacts)
        result["reviewed"] = recorded_digest == current_digest and not result["problems"]
    else:
        result["reviewed"] = is_valid(record, result["digest"]) and not problems
    status_items = [v for v in due.values() if v["plan"]["timing"] == "after_fix"]
    from workflow import jira_tests
    linked_checkpoint = jira_tests.acceptance_checkpoint(rules)
    if checkpoint == linked_checkpoint and status_items and all("jira_status" in v for v in status_items):
        result.update(mode="jira_status", reviewed=not problems)
    result["outcome"] = checkpoint_outcome(result)
    point = rules["checkpoints"][index]
    handoff_request = "核对列出的用例、范围、预期与缺口；选择验收、补测/返工、不适用、延期或接受风险。"
    handoff_return = "执行人、环境、精确提交 SHA、步骤、实际结果及可回查日志/报告；未执行须说明原因。"
    if configured_automatic:
        handoff_request = "核对已选修复后检查项及缺失证据；结果符合预期后自动记录首轮事实，最终验收按后续检查点处理。"
    if checkpoint == linked_checkpoint:
        handoff_request = ("编码完成后，由用户与 Agent 在 Jira 创建或复用 Test，并通过「已链接工作项」关联当前任务；"
                           "重新读取 Test Type、用例版本和链接。按项目配置核对受管类型，若无法形成受管用例请调整 Jira 或验收方案后重试。")
        handoff_return = ("按执行结果验收的用例需精确提交 SHA（当前完整 SHA）的 PASS 证据及用户逐项确认；项目配置状态接纳的用例只回读 Jira 状态，无需逐项 accept；"
                          "需要本地环境时先提供可操作启动步骤、前置条件和失败日志要求。")
    result["handoff"] = {
        "title": point["title"],
        "verify": [{"item_id": k, "case_ref": v["plan"]["case_ref"],
                    "method": v["plan"]["method"], "repository": v["plan"]["repository"],
                    "target_revision": v["plan"]["target_revision"],
                    "steps": v["plan"].get("steps", "打开用例引用并按用例步骤执行；缺少步骤时先补齐"),
                    "expected": v["plan"]["criterion"], "expected_result": v["plan"]["expected_result"],
                    "decision_valid": v["decision_valid"]} for k, v in due.items()],
        "request": handoff_request,
        "return": handoff_return,
    }
    return result


def checkpoint_digest(base, task, checkpoint, required_outcome=None):
    rules = config(base, task)
    if not enabled(task, rules):
        raise ValueError("当前任务类型未配置可用的质量确认，不能签发或复用方案授权")
    value = report(load(base, task), rules, context(base, task), base=base, task=task)
    view = value["checkpoints"].get(checkpoint)
    outcome = checkpoint_outcome(view or {})
    if not view or not view["reviewed"] or outcome == "rework" or (
            required_outcome is not None and outcome != required_outcome):
        raise ValueError("%s 尚未有效确认" % checkpoint)
    return view["digest"]


def q1_digest(base, task):
    rules = config(base, task)
    if not enabled(task, rules):
        raise ValueError("当前任务类型未配置可用的接管检查")
    return checkpoint_digest(base, task, rules["checkpoints"][0]["id"])


def q2_digest(base, task):
    rules = config(base, task)
    if not enabled(task, rules):
        raise ValueError("当前任务类型未配置可用的方案检查")
    return checkpoint_digest(base, task, rules["selection_checkpoint"], required_outcome="accept")


def check_proof(proof):
    try:
        at = datetime.fromisoformat(proof["at"].replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("确认 at 必须为带时区 ISO 时间") from error
    if at.tzinfo is None:
        raise ValueError("确认时间缺少时区")
    # Provenance is an auditable assertion, not authentication of the named person.


def check_decision(decision):
    check_proof(decision["proof"])
    outcome = decision["outcome"]
    if outcome in ("defer", "accept_risk", "rework"):
        if not decision.get("owner") or not decision.get("follow_up"):
            raise ValueError("延期、风险或返工需责任人和后续动作")
    if outcome == "defer" or "deadline" in decision:
        try:
            deadline = datetime.fromisoformat(decision.get("deadline", "").replace("Z", "+00:00"))
            confirmed = datetime.fromisoformat(decision["proof"]["at"].replace("Z", "+00:00"))
            if deadline.tzinfo is None or deadline <= confirmed:
                raise ValueError()
        except ValueError as error:
            raise ValueError("deadline 必须带时区且晚于确认时间；延期必须提供 deadline") from error


def remove_withdrawn_materials(model, ctx):
    """只对当前上下文的聚合生效，事件及回执按原上下文重放。"""
    withdrawn = set(ctx.get("withdrawn_repositories", ()))
    if withdrawn:
        model["items"] = {key: item for key, item in model["items"].items()
                          if item["plan"]["repository"] not in withdrawn}
        for name in withdrawn:
            model.get("verification", {}).pop(name, None)


def reduce(model, command, rules, ctx, *, historical=False, received_at=None):
    """确定性归约；重放时使用当时规则和上下文，不重新解释旧决定。"""
    action, p = command["action"], command["payload"]
    remove_withdrawn_materials(model, ctx)
    if action == "jira_status":
        from workflow import jira_tests
        model["jira_assessment"] = jira_tests.snapshot_assessment(p["snapshot"], rules, ctx, received_at=received_at)
    elif action == "verification":
        from workflow import verification
        verification.record(model, p, ctx, rules)
    elif action == "item":
        plan = p["plan"]
        points = {c["id"]: c for c in rules["checkpoints"]}
        if plan["checkpoint"] not in points or plan["timing"] != points[plan["checkpoint"]]["timing"]:
            raise ValueError("检查项阶段与检查点不一致")
        if plan["method"] not in rules["methods"]:
            raise ValueError("验证方式未在项目配置登记")
        if plan["repository"] not in ctx["repositories"]:
            raise ValueError("先登记所属任务仓库")
        if plan["expected_result"] == "FAIL" and plan["timing"] != "before_fix":
            raise ValueError("预期失败仅用于修复前复现")
        if rules.get("contract_revision", 1) >= 2:
            if plan["method"] == "manual" and not plan.get("steps"):
                raise ValueError("手工用例必须提供可操作 steps，不能只要求用户确认检查点")
            revision = plan["target_revision"]
            if not (exact_commit(revision) or exact_worktree(revision) or
                    (revision == "pending" and plan["timing"] == "after_fix")):
                raise ValueError("方案目标必须是精确代码；修复后尚未编码时用 pending，不能用分支名")
        item = model["items"].setdefault(plan["id"], {"plan": plan, "plan_version": 1,
                                                  "executions": [], "selection": None, "decision": None})
        if selection_plan(item["plan"], rules) != selection_plan(plan, rules):
            item["plan_version"] += 1
        item["plan"] = plan
    elif action in ("select", "execute", "decide"):
        if p["item_id"] not in model["items"]:
            raise ValueError("检查项不存在")
        item = model["items"][p["item_id"]]
        if action == "select":
            check_proof(p["proof"])
            if p["digest"] != plan_digest(item, rules, ctx):
                raise ValueError("方案已变化，请重新展示给用户确认")
            item["selection"] = p
        elif action == "execute":
            execution = p["execution"]
            method = rules["methods"].get(execution["method"], {})
            if execution["origin"] not in method.get("origins", []):
                raise ValueError("执行来源与验证方式不匹配")
            if any(e["id"] == execution["id"] for e in item["executions"]):
                raise ValueError("执行编号已存在；重试须使用新编号，历史不可覆盖")
            if execution["raw_result"] != "FAIL" and execution["failure_kind"] != "none":
                raise ValueError("非失败执行不能声明 failure_kind")
            if rules.get("contract_revision", 1) >= 2:
                revision = execution["target_revision"]
                if not exact_commit(revision) and not (exact_worktree(revision) and execution["origin"] in worktree_origins(method)):
                    raise ValueError("执行证据必须绑定完整提交 SHA；仅本地自动验证可使用精确 worktree 指纹，不接受分支名或短 SHA")
            scope = ctx.get("execution_scope_revisions", {}).get(p["item_id"])
            if scope is not None and execution_in_scope(execution, p["item_id"], ctx, received_at=received_at):
                execution = dict(execution, scope_revision=scope)
            item["executions"].append(execution)
        else:
            if p["digest"] != item_digest(item, rules, ctx):
                raise ValueError("用例或执行证据已变化，请重新确认")
            if not is_valid(item["selection"], plan_digest(item, rules, ctx)):
                raise ValueError("用例及验证方式尚未经用户选择")
            decision = p["decision"]
            check_decision(decision)
            if decision.get("evidence_id") and not any(e["id"] == decision["evidence_id"] for e in item["executions"]):
                raise ValueError("处置引用的执行记录不存在")
            if decision["outcome"] == "accept":
                selected = next((e for e in item["executions"] if e["id"] == decision.get("evidence_id")), None)
                plan = item["plan"]
                commit_point = rules.get("commit_evidence_checkpoint")
                ids = [c["id"] for c in rules["checkpoints"]]
                if commit_point and ids.index(plan["checkpoint"]) >= ids.index(commit_point) and not exact_commit(plan["target_revision"]):
                    raise ValueError("最终验收必须绑定完整提交 SHA；工作区测试不能直接充当提交后的验收证据")
                applicable = applicable_executions(plan, item["executions"], ctx)
                if not selected or not applicable or selected != applicable[-1]:
                    raise ValueError("通过处置必须关联当前用例、代码和方式的最后一次执行")
                live = ctx["repositories"][plan["repository"]].get("live_revision")
                if live and plan["timing"] == "after_fix" and live != plan["target_revision"]:
                    raise ValueError("本地代码已变化，执行证据与当前代码不一致")
                if selected["raw_result"] != plan["expected_result"]:
                    raise ValueError("原始结果不满足预期；只能补测或明确处置风险")
                if plan["expected_result"] == "FAIL" and selected["failure_kind"] != "assertion":
                    raise ValueError("环境失败或未知失败不能作为成功复现")
            item["decision"] = p
    elif action == "checkpoint":
        point = next((c for c in rules["checkpoints"] if c["id"] == p["checkpoint"]), None)
        if point and point.get("confirmation") == "automatic":
            raise ValueError("该检查点由系统依据执行证据自动记录，不接受重复用户确认")
        report = checkpoint_view(model, p["checkpoint"], rules, ctx, check_artifacts=not historical)
        if p["digest"] != report["digest"]:
            raise ValueError("检查点内容已变化，请重新展示确认")
        if report["problems"]:
            raise ValueError("；".join(report["problems"]))
        check_decision(p["decision"])
        if not model["items"] and p["checkpoint"] != rules["checkpoints"][0]["id"] and p["decision"]["outcome"] == "accept":
            raise ValueError("没有用例时不得宣称验收通过，需明确不适用或风险处置")
        model["checkpoints"][p["checkpoint"]] = p
    elif action == "auto_checkpoint":
        point = next((c for c in rules["checkpoints"] if c["id"] == p["checkpoint"]), None)
        if not point or point.get("confirmation") != "automatic":
            raise ValueError("当前检查点不允许自动记录")
        expected = automatic_checkpoint_digest(model, p["checkpoint"], rules, ctx, check_artifacts=not historical)
        if p["digest"] != expected:
            raise ValueError("首轮验证事实已变化，请重新读取执行证据")
        problems = automatic_checkpoint_problems(model, p["checkpoint"], rules, ctx, check_artifacts=not historical)
        if problems:
            raise ValueError("；".join(problems))
        model["checkpoints"][p["checkpoint"]] = dict(p, mode="automatic")
        model.setdefault("_automatic_decisions", {})[p["checkpoint"]] = {
            key: copy.deepcopy(item["decision"]) for key, item in model["items"].items()
            if item["plan"]["timing"] == "after_fix"
        }
    else:
        from workflow import quality_write
        quality_write.reduce(model, command, rules, ctx, check_artifacts=not historical)


def replay(state, ctx=None):
    model = {"items": {}, "checkpoints": {}, "publications": {}}
    for event in state["events"]:
        event_context = event["context"]
        if "execution_evidence_version" not in event_context:
            event_context = dict(event_context, execution_evidence_version=1)
        received_at = datetime.fromisoformat(event["at"]) if event_context["execution_evidence_version"] >= 9 else None
        reduce(model, event["command"], event["rules"], event_context, historical=True, received_at=received_at)
    if ctx is not None:
        remove_withdrawn_materials(model, ctx)
    return model


def report(state, rules, ctx, *, base, task):
    """当前报告必须绑定工位；历史归约不能冒充实时准入报告。"""
    if base is None or task is None or (ctx['run_id'], ctx['issue_key']) != (task['run_id'], task['issue_key']):
        raise ValueError('当前质量报告必须绑定工位与任务')
    model = replay(state, ctx)
    from workflow.quality_write import snapshot, checkpoint_body, publication_decision_snapshot
    publications = {key: dict(record, snapshot_current=record["snapshot"] == snapshot(model, rules, ctx, record.get("checkpoint")))
                    for key, record in model["publications"].items()}
    checkpoints = {c["id"]: checkpoint_view(model, c["id"], rules, ctx) for c in rules["checkpoints"]}
    from workflow import plan_review
    source_issues = plan_review.source_issues(base, task, rules)
    selection = checkpoints[rules['selection_checkpoint']]
    selection['source_issues'] = source_issues
    if source_issues:
        selection['problems'].extend(issue['message'] for issue in source_issues)
        selection['reviewed'] = False
        selection['outcome'] = checkpoint_outcome(selection)
    for cp, view in checkpoints.items():
        resolution = model.get("publication_decisions", {}).get(cp, {})
        if view["reviewed"]:
            view["publication_body"] = checkpoint_body(model, cp, rules, ctx)
        view["publication_snapshot"] = publication_decision_snapshot(view, view.get("publication_body"), ctx)
        resolved_snapshot = (model.get("_publication_material_snapshots", {}).get(cp)
                             if ctx.get("execution_evidence_version", 7) >= 7 else resolution.get("snapshot"))
        view["publication_resolved"] = bool(view["reviewed"] and resolved_snapshot == view["publication_snapshot"])
        view["publication_resolution"] = resolution if view["publication_resolved"] else None
        for record in publications.values():
            if record.get("checkpoint") == cp and record["snapshot_current"]:
                record["snapshot_current"] = record["body"] == view.get("publication_body")
        view["published"] = view["reviewed"] and any(r.get("checkpoint") == cp and r["snapshot_current"] and r["status"] == "verified"
                                                     for r in publications.values())
    result = {"issue_key": state["issue_key"], "run_id": state["run_id"], "revision": state["revision"],
            "context": ctx, "methods": rules["methods"],
            "items": {k: item_view(v, rules, ctx) for k, v in model["items"].items()},
            "checkpoints": checkpoints,
            "publications": publications,
            "verification": model.get("verification", {}),
            "boundary": "处置完成不等于测试全通过；本地确认来源由调用者提交，不能认证操作者身份。Jira 状态需外部回读。"}
    if ctx.get("withdrawn_repositories"):
        result["withdrawn_repositories"] = ctx["withdrawn_repositories"]
    return result


def review_packet(base, task, jira_snapshot):
    """同一研发确认时机展示方案、验收及当前应采 Jira 字段；不写状态。"""
    from workflow import jira_collect
    rules = config(base, task)
    ctx = context(base, task)
    current = report(load(base, task), rules, ctx, base=base, task=task)
    checkpoint = current['checkpoints'][rules['selection_checkpoint']]
    jira = jira_collect.collect(base, task, "design_review", jira_snapshot)
    return {"run_id": task["run_id"], "plan": {key: ctx["facts"].get(key) for key in rules["plan_fact_keys"]},
            "checkpoint": dict(checkpoint, id=rules["selection_checkpoint"]), "jira": jira,
            "problems": checkpoint["problems"] + ["Jira 当前待确认字段：" + key for key in jira["pending"]],
            "boundary": "一次展示研发决策；结构检查不证明设计正确。确认后分别记录同一决定来源，不重复询问；Jira 同步缺项仅暂停相应转换。"}


def validate_command(command):
    """仅验证输入格式；不证明门禁、授权或执行结果有效。"""
    quality_contract.validate(command, "quality-action.schema.json")
    if command["action"] == "verification" and "binding_version" in command["payload"]:
        raise ValueError("binding_version 由写入口生成，调用者不得指定")
    if command["action"] == "execute":
        execution = command["payload"]["execution"]
        if execution["raw_result"] == "NOT_RUN" and not execution.get("nonexecution_reason", "").strip():
            raise ValueError("$.payload.execution.nonexecution_reason：NOT_RUN 必须说明未执行原因；failure_kind 保持 none")


def recording_version(base):
    """仅记录实际可核实的本阶段版本，不能用首接管版本代替。"""
    from bootstrap import product_version
    try:
        version = product_version.describe(project_rules.product_root_from_station(base))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if version and not project_rules.scan_sensitive(project_rules.load_admission(station=base), version):
        return version
    return None


def apply(base, issue, run_id, revision, command):
    validate_command(command)
    with task_store.task_run_lock(base, issue, ownership=command['action'] not in ('receipt', 'readback')):
        task_store.resolve_issue(base, issue)
        task = task_store.read_task(base, issue)
        from workflow import station_takeover, external_sync
        takeover_publication = (command['action'] in ('draft', 'confirm', 'prepare_write', 'receipt', 'readback', 'defer')
            and external_sync.is_takeover_publication(task, command['payload'].get('id')))
        if command["action"] in ("receipt", "readback"):
            from workflow import sync_recovery
            sync_recovery.require_receipt(base, task)
        else:
            if takeover_publication:
                station_takeover.require_external(base, task)
            else:
                task_store.require_development(base, task)
        if task["run_id"] != run_id:
            raise ValueError("任务 run 已变化，拒绝旧请求")
        rules = config(base, task)
        if not enabled(task, rules) and not takeover_publication:
            raise ValueError("当前任务类型未启用质量检查")
        state = load(base, task)
        if takeover_publication and command['action'] == 'draft':
            if command['payload'].get('delivery_only'):
                raise ValueError('接管摘要需要正文核验')
            expected_id = external_sync.takeover_publication_id(base, task, replay(state)['publications'])
            if command['payload']['id'] != expected_id:
                raise ValueError('接管评论必须复用当前稳定发布编号，不能另发重复评论')
        if type(revision) is not int or state["revision"] != revision:
            raise ValueError("质量日志 revision 不一致：expected=%s actual=%s；此值不是任务 revision，请读取 quality.py status" % (revision, state["revision"]))
        ctx = context(base, task)
        if command["action"] == "verification" and command["payload"].get("kind") == "source_sync":
            from workflow import source_sync
            command = copy.deepcopy(command)
            p = command["payload"]
            repository = next((r for r in task["repositories"] if r["repository"] == p.get("repository")), None)
            if not repository or (repository.get("worktree") or {}).get("status") != "prepared":
                raise ValueError("来源同步必须核对当前任务已准备的工作树")
            p["sync"] = source_sync.impact(repository["worktree"]["path"], repository["work_branch"],
                                           repository["base_sha"], p.get("source_revision", ""),
                                           p.get("before_merge_revision", ""))
            p["binding_version"] = 2
        if command["action"] == "prepare_write":
            from workflow.quality_write import check_unresolved_runs
            check_unresolved_runs(base, task, replay(state)["publications"][command["payload"]["id"]]["body"])
            if takeover_publication:
                from workflow import jira_watermark, external_sync
                if not external_sync.takeover_sources(base, task) or not jira_watermark.summary_ready(base, task):
                    raise ValueError("接管摘要发送前必须回读核验四项接管标记及源码基线")
                marker = jira_watermark.status(base, task)
                snapshot = command["payload"].get("takeover_snapshot", {})
                # 回读失败或发现新归属必须撤销旧本地证明，不能留下可继续写入的缓存。
                jira_watermark.complete(base, issue, 'unknown', snapshot)
                from workflow import jira_ownership
                jira_ownership.require(base, issue)
                fields, issue_type = jira_watermark.issue_from(snapshot, issue)
                if (not snapshot.get("source_ref") or issue_type != marker["issue_type_id"]
                        or not jira_watermark.markers_equal(jira_watermark.marker_values(fields, marker, snapshot),
                            marker["expected_fields"], marker["marker_fields"]["begin_at"])
                        or snapshot.get("current_user", {}).get("accountId") != marker["actor"]["accountId"]):
                    raise ValueError("接管摘要写前回读标记或 Jira 登录用户已变化，先核实归属")
                body = replay(state)["publications"][command["payload"]["id"]]["body"]
                if body != external_sync.takeover_body(task, command["payload"]["id"], jira_watermark.status(base, task), external_sync.takeover_sources(base, task)):
                    raise ValueError("接管摘要与已核验的标记、登录用户或仓库分支不一致；重新生成并确认")
            elif "takeover_snapshot" in command["payload"]:
                raise ValueError("takeover_snapshot 仅用于当前 run 的接管摘要")
        model = replay(state, ctx)
        action, payload = command['action'], command['payload']
        bound_checkpoint = payload.get('checkpoint') if action in ('checkpoint', 'draft') else None
        if action in ('confirm', 'prepare_write'):
            bound_checkpoint = model['publications'].get(payload['id'], {}).get('checkpoint')
        if bound_checkpoint == rules['selection_checkpoint']:
            from workflow import plan_review
            issues = plan_review.source_issues(base, task, rules)
            if issues:
                raise ValueError('；'.join(issue['message'] + '；' + issue['recovery'] for issue in issues))
        if action == 'prepare_write':
            body = model['publications'][payload['id']]['body']
            if project_rules.scan_sensitive(project_rules.load_admission(station=base), body):
                raise ValueError('对外正文含敏感内容；未生成发送意图，正文已隐藏')
        received_at = datetime.now(timezone.utc)
        event_context = dict(ctx, execution_evidence_version=EVIDENCE_VERSION)
        reduce(model, command, rules, event_context, received_at=received_at)
        if command["action"] == "verification":
            from workflow import verification
            verification.verify_artifacts(command["payload"])
        event = {"at": received_at.isoformat(), "command": copy.deepcopy(command),
                 "rules": rules, "context": event_context}
        # 仅随协作节点的历史输入留存登记时的版本，不改任务 facts、初始接管标记或确认。
        # v2 起只把声明的项目事实纳入检查点摘要，老读者也可按原规则回放。
        version_key = "agenticops_recording_version"
        if (action in ("checkpoint", "auto_checkpoint", "jira_status")
                and rules.get("publication_mode") == "collaboration"
                and rules.get("contract_revision", 1) >= 2
                and version_key not in rules["intake_fact_keys"] + rules.get("plan_fact_keys", [])):
            if version := recording_version(base):
                event_context["facts"] = dict(ctx["facts"], **{version_key: version})
        scanned = copy.deepcopy(event)
        if command["action"] == "verification":
            # 已核验的本地 Jar 路径是私有恢复元数据，不进入 Jira 摘要。
            # 仅豁免这两个路径字段，其它用户材料继续按项目规则扫描。
            for jar in scanned["command"]["payload"].get("jars", []):
                for key in ("built_path", "consumed_path"):
                    if key in jar:
                        jar[key] = "<local-artifact>"
        text = json.dumps(scanned, ensure_ascii=False)
        if project_rules.scan_sensitive(project_rules.load_admission(station=base), text):
            raise ValueError("质量输入含敏感内容，请脱敏后重新提交；未保存正文")
        state["events"].append(event)
        state["revision"] += 1
        quality_contract.validate(state, "quality-state.schema.json")
        path = state_path(base, task)
        # fsync before rename and fsync directory: intent must survive a process crash before external send.
        temporary = path.with_name(".%s.%s.tmp" % (path.name, os.getpid()))
        try:
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(state, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            if temporary.exists():
                temporary.unlink()
        if command["action"] == "jira_status":
            ctx = dict(ctx, jira_assessment=model["jira_assessment"])
        try:
            result = report(state, rules, ctx, base=base, task=task)
        except (ValueError, OSError, KeyError, TypeError) as error:
            return {"local_write": "committed", "revision": state["revision"], "run_id": task["run_id"],
                    "sync_actions": [], "sync_diagnostics": ["质量记录已保存，但报告生成失败（%s）；先查询，不得重复 apply" % type(error).__name__]}
        from workflow import external_sync
        result.update(external_sync.safe_actions(base, task, result))
        if action == "prepare_write":
            record = model["publications"][payload["id"]]
            if record.get("body_transport") == "literal-html-v1":
                from workflow.quality_write import native_comment_request
                result["native_request"] = native_comment_request(record)
        return result


def advance_problems(base, task, target):
    rules = config(base, task)
    if not rules and project_rules.class_spec(project_rules.load_admission(station=base), task["task_class"]).get("quality_mode") == "recorded_decision":
        raise ValueError("质量模式已启用但 quality.json 缺失，不能降级为无检查")
    if not enabled(task, rules):
        return []
    points = rules["stage_checkpoints"].get(target, [])
    if not points:
        return []
    current = report(load(base, task), rules, context(base, task), base=base, task=task)
    problems = []
    for cp in points:
        view = current["checkpoints"][cp]
        if not view["reviewed"] or checkpoint_outcome(view) == "rework":
            pending = "首轮事实尚未有效记录" if view["mode"] == "automatic" else "尚未确认处置"
            problems.append("质量检查点 %s（%s）%s：%s；%s 使用 quality.py status 的 handoff 展示具体用例、步骤、预期、版本和证据要求。"
                            % (cp, view["handoff"]["title"], pending, "；".join(view["problems"]), view["handoff"]["request"]))
        checkpoint_decision = (view["decision"] or {}).get("decision", {})
        if checkpoint_decision.get("deadline") and datetime.fromisoformat(
                checkpoint_decision["deadline"].replace("Z", "+00:00")) <= datetime.now(timezone.utc):
            problems.append("检查点 %s 延期已到期，需重新处置" % cp)
        for key in view["due"]:
            d = current["items"][key].get("decision")
            if d and d["decision"].get("deadline"):
                if datetime.fromisoformat(d["decision"]["deadline"].replace("Z", "+00:00")) <= datetime.now(timezone.utc):
                    problems.append("%s 延期已到期，需重新处置" % key)
    return problems


def cli_report(result, *, full=False):
    """只压缩展示，不修改判定、证据或待执行载荷。"""
    if full or "context" not in result:
        return result
    view = {key: value for key, value in result.items() if key not in ("context", "methods")}
    view["checkpoints"] = {key: {name: value for name, value in row.items()
        if name not in ("publication_body", "publication_snapshot")}
        for key, row in result.get("checkpoints", {}).items()}
    view["publications"] = {key: {name: value for name, value in row.items()
        if name not in ("body", "snapshot")}
        for key, row in result.get("publications", {}).items()}
    view["details"] = {"command": "quality.py status --full", "issue_key": result["issue_key"],
                       "run_id": result["run_id"], "omitted": ["context", "methods", "publication bodies/snapshots"]}
    return view


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("status", "review", "apply", "validate", "checklist"))
    parser.add_argument("--dir", default=".")
    parser.add_argument("--issue-key")
    parser.add_argument("--input")
    parser.add_argument("--expected-run-id")
    parser.add_argument("--expected-revision", type=int)
    parser.add_argument("--full", action="store_true", help="展开完整上下文及历史发布正文；默认保留检查点、阻塞和下一动作")
    args = parser.parse_args()
    try:
        if args.command == "validate":
            if not args.input:
                raise ValueError("validate 需要 --input JSON 文件")
            validate_command(json.loads(Path(args.input).read_text(encoding="utf-8")))
            print(json.dumps({"contract_valid": True, "boundary": "仅输入格式有效；未检查任务授权、证据和门禁"}, ensure_ascii=False))
            return 0
        if args.command == "checklist":
            from workflow import acceptance_checklist
            document = project_rules.read_json_object(Path(args.input)) if args.input else {}
            with task_store.task_state_lock(args.dir, execution=False):
                task = task_store.read_task(args.dir, args.issue_key)
                issue = task_store.validate_issue_key(args.issue_key) if args.issue_key else (task or {}).get("issue_key")
                if not issue:
                    raise ValueError("无当前 run；请指定 --issue-key")
                if task is not None:
                    if set(document) - {"jira"}:
                        raise ValueError("当前任务已有 run；使用原 run 证据核验，不以外部材料覆盖当前结果")
                    result = acceptance_checklist.managed(args.dir, task, document.get("jira"))
                else:
                    if not document:
                        raise ValueError("无当前 run；请提供 Jira 和已有成果的原生回读 --input")
                    result = acceptance_checklist.external(args.dir, issue, document)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        issue = task_store.resolve_issue(args.dir, args.issue_key)
        if args.command == "apply":
            if args.input is None or args.expected_run_id is None or args.expected_revision is None:
                raise ValueError("apply 需要 input、expected-run-id 和 expected-revision")
            result = apply(args.dir, issue, args.expected_run_id, args.expected_revision,
                           json.loads(Path(args.input).read_text(encoding="utf-8")))
        else:
            task = task_store.read_task(args.dir, issue)
            rules = config(args.dir, task)
            if not enabled(task, rules):
                raise ValueError("当前任务未启用质量检查")
            if args.command == "review":
                if not args.input:
                    raise ValueError("review 需要原生 Jira 字段/转换快照 --input")
                result = review_packet(args.dir, task, json.loads(Path(args.input).read_text()))
            else:
                result = report(load(args.dir, task), rules, context(args.dir, task), base=args.dir, task=task)
            from workflow import external_sync
            result.update(external_sync.safe_actions(args.dir, task, result if args.command == "status" else None))
        print(json.dumps(cli_report(result, full=args.full), ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        print("质量记录失败：%s" % error, file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())

"""同一 run 的方案修订事务；保留源码与交付历史，不签发新授权。"""
from __future__ import annotations

import copy
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from workflow import engineering_baseline as baseline, git_refs, project_rules, quality, repository_delivery
from workflow import station_operation as operations, station_source as source, task_store

STAGES = ("design_review", "implementation", "pr_review", "ci_validation")


def rollback_problem(base, product_root, *, retained_only=False):
    """读取跨撤回代际回退所需事实，调用端持有产品切换独占租约。"""
    from workflow import station_context, task_handoff

    binding = station_context.read_binding(base)
    if Path(binding["product_root"]).resolve() != Path(product_root).resolve():
        raise ValueError("登记工位的产品绑定不一致")
    operation = operations.read(base)
    task = task_store.read_current(base)["current"]
    if retained_only:
        if task is None:
            return None
        entries = task["engineering_baseline"]["repositories"]
        withdrawn = task_store.withdrawn_repositories(task)
        if operation and operation["kind"] == "replan" and operation["status"] != "done":
            withdrawn.update(operation["request"].get("prepared", {}).get("withdrawn", {}))
        for name, row in withdrawn.items():
            if row["source"]["head"] != entries[name]["commit_sha"]:
                return "当前任务 %s 撤回仓 %s 保留了非基线检出" % (task["issue_key"], name)
        return None
    if operation and operation["status"] != "done" and operation["kind"] == "replan":
        if operation["request"].get("prepared", {}).get("withdrawn"):
            return "撤回操作 %s 尚未完成" % operation["operation_id"]
        step = operation["steps"].get("current")
        if step and task != step["expected"]:
            event = step["expected"]["history"][-1]
            if "ts" in event or "jira_test_coverage" in event:
                return "返工操作 %s 的任务状态写入意图需由当前版本恢复" % operation["operation_id"]
    if task is None:
        return None
    if task_store.withdrawn_repositories(task) or task_handoff.restored_withdrawals(task):
        return "当前任务 %s 已记录撤回仓或接续批次" % task["issue_key"]
    # 这些操作会从事件上下文计算摘要。旧版不会排除其中的新版证据标记。
    context_bound_actions = {"checkpoint", "auto_checkpoint", "draft", "confirm", "prepare_write", "publication_decision"}
    for event in quality.load(base, task)["events"]:
        action = event["command"]["action"]
        if action in context_bound_actions and "execution_evidence_version" in event["context"]:
            return "当前任务 %s 的 %s 记录使用了新版质量证据" % (task["issue_key"], action)
        if action == "execute" and "executed_at" in event["command"]["payload"]["execution"]:
            return "当前任务 %s 的执行证据记录了实际执行时间" % task["issue_key"]
    return None


def raw(task):
    return {key: copy.deepcopy(value) for key, value in task.items() if key not in ("_revision", "repositories")}


def sources(base, value):
    rows = source.inspect(base, value)
    for name, row in rows.items():
        row["fingerprint"] = quality.git_revision(source.repository_path(base, name))
    return rows


def remote_head(path, origin, branch):
    return remote_heads(path, origin, (branch,)).get(branch)


def remote_heads(path, origin, branches):
    heads = tuple(baseline.ref_name(branch) for branch in branches)
    output = source.git(path, "ls-remote", "--refs", origin, *("refs/heads/" + head for head in heads)).stdout
    return git_refs.parse_head_response(output, heads)


def project(base):
    product, project_id = project_rules.station_context(base)
    profile = project_rules.load_profile(root=product, project=project_id)
    root = project_rules.project_root(product, project_id)
    return profile, root, profile["repositories"]["repositories"]


def observed_time(value, field):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.utcoffset() is not None:
            return stamp
    except (ValueError, AttributeError, TypeError):
        pass
    raise ValueError(field + " 需要带时区的时间")


def withdrawal_readback(path, name, binding, readback):
    fields = {"repository", "head_repository", "head_branch", "complete", "source_ref", "observed_at", "pull_requests"}
    if (not isinstance(readback, dict) or set(readback) != fields or readback["complete"] is not True
            or readback["repository"] != name or readback["head_repository"] != name
            or readback["head_branch"] != binding["work_branch"] or not isinstance(readback["pull_requests"], list)):
        raise ValueError("撤回需要登记仓库及同仓工作分支的完整 GitHub PR 回读：" + name)
    baseline.text(readback["source_ref"], "GitHub PR 回读来源")
    observed_time(readback["observed_at"], "GitHub PR observed_at")
    prs = {}
    for row in readback["pull_requests"]:
        if (not isinstance(row, dict) or set(row) != {"number", "head", "target_branch", "state", "merged"}
                or type(row["number"]) is not int or row["number"] < 1 or row["number"] in prs
                or not repository_delivery.valid_sha(row["head"]) or row["state"] not in ("OPEN", "CLOSED")
                or row["merged"] is not False):
            raise ValueError("PR 回读不明确、重复或包含已合并交付，不能撤回：" + name)
        baseline.ref_name(row["target_branch"])
        ref = "refs/pull/%s/head" % row["number"]
        if source.git(path, "ls-remote", "--refs", "origin", ref).stdout.strip() != row["head"] + "\t" + ref:
            raise ValueError("PR Head 与原生回读不一致：%s #%s" % (name, row["number"]))
        prs[row["number"]] = row
    recorded = ((binding.get("observation") or {}).get("results") or {}).get("pull_request")
    if recorded and str(recorded) not in {str(number) for number in prs}:
        raise ValueError("撤回未核对登记的 PR：" + name)
    return [prs[number] for number in sorted(prs)]


def pending_ancestry(path, repository, comparisons):
    shallow = source.git(path, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    unresolved = []
    for candidate, target in comparisons:
        if candidate == target:
            raise ValueError("撤回仓候选已进入远端目标分支：" + repository)
        status = source.git(path, "merge-base", "--is-ancestor", candidate, target, check=False).returncode
        if status == 0:
            raise ValueError("撤回仓候选已进入远端目标分支：" + repository)
        if status != 1 or shallow:
            unresolved.append((candidate, target))
    return unresolved


def require_unmerged_candidates(path, repository, origin, baseline_sha, remote_head, pull_requests, target_heads):
    candidates = {remote_head} | {row["head"] for row in pull_requests}
    targets = set(target_heads.values()) - {None}
    comparisons = sorted((sha, head) for sha in candidates - {None, baseline_sha} for head in targets)
    if not comparisons:
        return
    unresolved = pending_ancestry(path, repository, comparisons)
    if not unresolved:
        return
    # 只下载证明包含关系所需的提交图，工作树、refs 和对象库继续保留原样。
    with tempfile.TemporaryDirectory(prefix="ao-withdraw-ancestry-") as temporary:
        object_format = "sha256" if len(baseline_sha) == 64 else "sha1"
        source.git(temporary, "init", "--bare", "--object-format=" + object_format)
        commits = sorted({sha for pair in unresolved for sha in pair})
        fetched = source.git(temporary, "fetch", "--no-tags", "--filter=tree:0", "--", origin, *commits, check=False)
        if fetched.returncode or pending_ancestry(temporary, repository, unresolved):
            raise ValueError("撤回仓候选与远端目标分支的包含关系无法核实：" + repository)


def prepare_withdrawal(base, task, name, request, state, remote):
    binding = task["task_repositories"][name]
    entry = task["engineering_baseline"]["repositories"][name]
    path = source.repository_path(base, name)
    if state["dirty"] or state["branch"] not in (binding["work_branch"], source.baseline_branch(entry) or ""):
        raise ValueError("撤回需要洁净的冻结基线或已登记工作分支：" + name)
    if binding["deliveries"] or (binding.get("observation") or {}).get("follow_up_after_pr"):
        raise ValueError("仓库有已登记交付或待补修，不能撤回：" + name)
    if not isinstance(request, dict) or not {"readback"} <= set(request) <= {"readback", "owner", "handoff_ref"}:
        raise ValueError("撤回需要 GitHub 回读以及有成果时的交接依据：" + name)
    prs = withdrawal_readback(path, name, binding, request["readback"])
    if any(row["state"] == "OPEN" and row["head"] != remote for row in prs):
        raise ValueError("开放 PR Head 与登记远端工作分支不一致：" + name)
    preserved = {entry["commit_sha"], remote} | {row["head"] for row in prs}
    ref = source.git(path, "rev-parse", "--verify", "--quiet", "refs/heads/" + binding["work_branch"], check=False)
    if ref.returncode not in (0, 1) or (ref.returncode == 0 and ref.stdout.strip() not in preserved):
        raise ValueError("登记工作分支含未核实保全的提交：" + name)
    if (state["head"] != entry["commit_sha"]
            and (state["branch"] != binding["work_branch"] or state["head"] not in preserved)):
        raise ValueError("撤回前须核实当前检出已保全为同仓工作分支或 PR 的远端提交：" + name)
    pending_pr = any(row["state"] == "OPEN" or row["head"] != entry["commit_sha"] for row in prs)
    if pending_pr or (remote is not None and remote != entry["commit_sha"]) or "owner" in request or "handoff_ref" in request:
        baseline.text(request.get("owner"), "撤回仓后续责任人")
        baseline.text(request.get("handoff_ref"), "撤回仓独立交接来源")
    primary_target = binding["target_branch"]
    other_targets = {row["target_branch"] for row in prs} - {primary_target}
    heads = remote_heads(path, "origin", (primary_target, *sorted(other_targets)))
    required_targets = {primary_target} | {row["target_branch"] for row in prs
                                          if row["state"] == "OPEN" or row["head"] != entry["commit_sha"]}
    missing_targets = sorted(branch for branch in required_targets if not heads.get(branch))
    if missing_targets:
        raise ValueError("撤回仓远端目标分支无法核实：%s（%s）" % (name, "、".join(missing_targets)))
    require_unmerged_candidates(path, name, entry["origin"], entry["commit_sha"], remote, prs, heads)
    result = {"binding": binding, "source": state, "remote_head": remote, "target_head": heads[primary_target],
              "pull_requests": prs, "owner": request.get("owner"), "handoff_ref": request.get("handoff_ref")}
    if other_targets:
        result["pull_request_target_heads"] = {branch: heads.get(branch) for branch in sorted(other_targets)}
    return result


def require_withdrawal_readback_times(prepared, readbacks, ready_at=None):
    withdrawals = prepared.get("withdrawn", {})
    if not withdrawals and readbacks is None:
        return
    if not isinstance(readbacks, dict) or not withdrawals or readbacks.keys() != withdrawals.keys():
        raise ValueError("apply 须提供每个待撤回仓的最新原生 GitHub 回读")
    prepared_at = (observed_time(prepared["prepared_at"], "撤回准备时间")
                   if "prepared_at" in prepared else None)
    after = observed_time(ready_at, "本次工位准备时间") if ready_at is not None else None
    for name, readback in readbacks.items():
        request = prepared["request"]["withdrawals"][name]
        observed = observed_time(readback.get("observed_at") if isinstance(readback, dict) else None,
                                 "GitHub PR observed_at")
        previous = observed_time(request["readback"]["observed_at"], "原 GitHub PR observed_at")
        if observed <= max(previous, prepared_at or previous) or observed > datetime.now(timezone.utc):
            raise ValueError("apply 须使用本次 prepare 完成后采集的真实 GitHub 回读：" + name)
        if after is not None and observed <= after:
            raise ValueError("apply 须使用本次工位准备完成后采集的最新 GitHub 回读：" + name)


def recheck_withdrawals(base, task, prepared, readbacks):
    quality_state = quality.load(base, task)
    if quality_state["revision"] != prepared["quality_revision"]:
        raise ValueError("撤回准备后质量记录已变化，请重新 prepare")
    model = quality.replay(quality_state, {"withdrawn_repositories": task_store.withdrawn_repositories(task)})
    impact = prepared["request"]["impact"]
    require_replacement_checks(model["items"], impact, task_store.active_item_dependencies(task), prepared["withdrawn"])
    require_affected_items(model["items"], impact)
    for name, confirmed in prepared["withdrawn"].items():
        request = prepared["request"]["withdrawals"][name]
        current = prepare_withdrawal(base, task, name, dict(request, readback=readbacks[name]),
                                     confirmed["source"], confirmed["remote_head"])
        if current != confirmed:
            raise ValueError("撤回仓的 PR 或远端目标事实已变化，请重新 prepare：" + name)


def require_replacement_checks(items, impact, dependencies, withdrawals):
    retired = {key: set(names) - withdrawals.keys() for key, names in dependencies.items()
               if key in items and items[key]["plan"]["repository"] in withdrawals and set(names) - withdrawals.keys()}
    replacements = impact.get("replacement_checks", {})
    if not isinstance(replacements, dict) or replacements.keys() != retired.keys():
        raise ValueError("撤回执行仓后仍有保留仓的联合验收须明确替代检查：" + "、".join(sorted(retired)))
    impacted_repositories = set(impact["repositories"])
    for key, checks in replacements.items():
        missing = retired[key] - impacted_repositories
        if missing:
            raise ValueError("联合验收涉及的保留仓未列入影响范围：" + "、".join(sorted(missing)))
        if (not isinstance(checks, list) or not checks or any(not isinstance(item, str) for item in checks)
                or len(set(checks)) != len(checks) or not set(checks) <= set(impact["items"])):
            raise ValueError("联合验收的替代检查必须是本次受影响的已登记检查项：" + key)
        covered = set()
        for item_id in checks:
            plan = items[item_id]["plan"]
            if plan["repository"] in withdrawals or plan["timing"] != "after_fix":
                raise ValueError("联合验收的替代检查必须是保留仓的修复后检查项：" + item_id)
            names = impact.get("cross_repository_checks", {}).get(item_id, dependencies.get(item_id, []))
            covered.update(names or [plan["repository"]])
        if not retired[key] <= covered:
            raise ValueError("替代检查未覆盖联合验收的保留仓：" + key)


def require_affected_items(items, impact):
    expected = {key for key, item in items.items() if item["plan"]["repository"] in impact["repositories"]}
    missing = expected - set(impact["items"])
    if missing:
        raise ValueError("影响分析遗漏受影响仓库的检查项：" + "、".join(sorted(missing)))


def prepare(base, issue, run_id, request, *, prepared_at=None):
    """只读准备，调用方原生保存输出并展示给研发确认。"""
    task = task_store.check_expected_run(base, issue, run_id)
    task_store.require_development(base, task)
    if task.get("stage") not in STAGES or task.get("outcome") != "in_progress":
        raise ValueError("只有进行中的设计、实现、PR 审查或 CI 阶段可以返工")
    required = {"reason", "facts", "repositories", "additions", "impact"}
    if not isinstance(request, dict) or not required <= set(request) <= required | {"follow_up", "withdrawals"}:
        raise ValueError("返工输入需要 reason/facts/repositories/additions/impact")
    baseline.text(request["reason"], "reason")
    rules = quality.config(base, task)
    permitted = set(rules.get("plan_fact_keys", [])) or {"fix_plan"}
    if not isinstance(request["facts"], dict) or not set(request["facts"]) <= permitted:
        raise ValueError("返工只能更新项目声明的方案事实，不能修改运行身份或其它受管事实")
    if not all(isinstance(request[key], dict) for key in ("repositories", "additions", "impact")):
        raise ValueError("返工范围、增仓和影响分析必须为对象")
    follow_up = request.get("follow_up", {})
    if (not isinstance(follow_up, dict) or not set(follow_up) <= set(task["task_repositories"])
            or any(mode not in ("reuse", "new_branch") for mode in follow_up.values())):
        raise ValueError("补修必须引用已登记仓库并声明 reuse 或 new_branch")
    withdrawals = request.get("withdrawals", {})
    if not isinstance(withdrawals, dict):
        raise ValueError("withdrawals 须按已登记的任务仓提供撤回事实")
    if not request["facts"] and not request["repositories"] and not request["additions"] and not follow_up and not withdrawals:
        raise ValueError("返工请求没有任何变更")
    if not set(request["repositories"]) <= set(task["task_repositories"]):
        raise ValueError("范围修订必须引用已登记仓库，不允许删除登记规避交付")
    _, root, catalog = project(base)
    profile = json.loads((root / "engineering-profiles.json").read_text())["profiles"][task["engineering_baseline"]["profile"]["id"]]
    if baseline.digest(profile) != task["engineering_baseline"]["profile"]["digest"]:
        raise ValueError("工程 Profile 已变化，不能在线猜测旧任务规则")
    additions = request["additions"]
    if not set(additions) <= set(profile.get("optional_repositories", [])) or set(additions) & set(task["engineering_baseline"]["repositories"]):
        raise ValueError("只能增加 Profile 明确允许且尚未冻结的可选仓")
    all_names = set(task["task_repositories"]) | set(additions)
    if (not set(withdrawals) <= set(task["task_repositories"])
            or set(withdrawals) & (set(request["repositories"]) | set(follow_up))
            or (withdrawals and not all_names - withdrawals.keys())):
        raise ValueError("仅可撤回已登记的任务仓，须保留当前任务仓，且不得同时修订或补修待撤仓")
    impact = request["impact"]
    impact_fields = {"repositories", "items", "rationale"}
    if not impact_fields <= set(impact) <= impact_fields | {"cross_repository_checks", "replacement_checks"}:
        raise ValueError("impact 需要 repositories/items/rationale")
    baseline.text(impact["rationale"], "impact.rationale")
    for key in ("repositories", "items"):
        if not isinstance(impact[key], list) or any(not isinstance(item, str) for item in impact[key]) or len(impact[key]) != len(set(impact[key])):
            raise ValueError("impact.%s 必须为不重复的引用数组" % key)
    changed = set(request["repositories"]) | set(additions) | set(follow_up) | set(withdrawals)
    if not changed <= set(impact["repositories"]) <= all_names:
        raise ValueError("影响分析必须覆盖变更仓库且不能引用未知仓库")
    quality_state = quality.load(base, task)
    model = quality.replay(quality_state, {"withdrawn_repositories": task_store.withdrawn_repositories(task)})
    if not set(impact["items"]) <= set(model["items"]):
        raise ValueError("影响分析引用了未知检查项")
    cross_checks = impact.get("cross_repository_checks", {})
    if not isinstance(cross_checks, dict) or not set(cross_checks) <= set(impact["items"]):
        raise ValueError("跨仓验证须引用本次受影响的已登记检查项")
    dependencies = task_store.active_item_dependencies(task)
    affected_dependencies = {key for key, names in dependencies.items()
                             if key in model["items"] and set(names) & withdrawals.keys()
                             and model["items"][key]["plan"]["repository"] not in withdrawals}
    if not affected_dependencies <= cross_checks.keys():
        raise ValueError("须明确替换仍依赖待撤回仓的验收项：" + "、".join(sorted(affected_dependencies - cross_checks.keys())))
    for key, names in cross_checks.items():
        plan = model["items"][key]["plan"]
        if names == [] and key in affected_dependencies and plan["repository"] in impact["repositories"]:
            continue
        if (not isinstance(names, list) or any(not isinstance(name, str) for name in names)
                or len(set(names)) != len(names) or len(names) < 2
                or plan["repository"] not in names or not set(names) <= set(impact["repositories"]) - withdrawals.keys()
                or plan["timing"] != "after_fix"
                or not rules.get("methods", {}).get(plan["method"], {}).get("origins")):
            raise ValueError("跨仓验收须列出受影响仓库，并采用可回读实际执行的修复后检查项：" + key)
    require_replacement_checks(model["items"], impact, dependencies, withdrawals)
    require_affected_items(model["items"], impact)
    if request["facts"] and not impact["repositories"]:
        raise ValueError("方案变化必须明确影响仓库，不能用空映射放行")
    before = sources(base, task["engineering_baseline"])
    remote = {}
    for name, binding in task["task_repositories"].items():
        if name not in withdrawals and before[name]["branch"] != binding["work_branch"]:
            raise ValueError("现有仓库不在登记分支：" + name)
        remote[name] = remote_head(source.repository_path(base, name), "origin", binding["work_branch"])
    withdrawn = {name: prepare_withdrawal(base, task, name, row, before[name], remote[name])
                 for name, row in withdrawals.items()}
    entries = {}
    generated = task_store.generated_work_branch(base, task)
    for name, row in list(request["repositories"].items()) + list(additions.items()):
        expected = {"scope", "verification"} | ({"ref_name", "commit_sha"} if name in additions else set())
        if not isinstance(row, dict) or set(row) != expected:
            raise ValueError("仓库修订字段无效：" + name)
        if name in additions:
            branch = baseline.ref_name(row["ref_name"])
            if not isinstance(row["commit_sha"], str) or not baseline.SHA.fullmatch(row["commit_sha"]):
                raise ValueError("增仓必须声明完整 SHA")
            if name not in catalog or remote_head(base, catalog[name]["origin"], branch) != row["commit_sha"]:
                raise ValueError("新增仓目标引用与预期 SHA 不一致：" + name)
            if remote_head(base, catalog[name]["origin"], generated):
                raise ValueError("新增仓的远端同名工作分支已存在")
            path = source.repository_path(base, name)
            if path.exists():
                source.identity(path, catalog[name]["origin"])
                source.require_clean(path)
                if source.git(path, "show-ref", "--verify", "--quiet", "refs/heads/" + generated, check=False).returncode == 0:
                    raise ValueError("新增仓的本地同名工作分支已存在")
            value = baseline.freeze({"id": profile["id"], "revision": profile["revision"], "repositories": [name]}, catalog,
                {name: {"verification": "verified", "ref_kind": "branch", "ref_name": branch,
                        "commit_sha": row["commit_sha"], "resolution_source": "explicit_replan", "rule_version": "replan-v1"}},
                {"replan_run": run_id})
            entries[name] = value["repositories"][name]
            baseline.task_repository(value, name, generated, branch, row["scope"], row["verification"])
        else:
            old = task["task_repositories"][name]
            baseline.task_repository(task["engineering_baseline"], name, old["work_branch"], old["target_branch"], row["scope"], row["verification"])
    follow_ups = {}
    for name, mode in follow_up.items():
        binding = task["task_repositories"][name]
        observed = before[name]
        delivery = repository_delivery.current(binding, observed["head"])
        if not delivery or remote[name] not in (None, observed["head"]):
            raise ValueError("补修前须核对已合并候选及远端未交付成果：" + name)
        next_branch = None
        if mode == "new_branch":
            if observed["dirty"]:
                raise ValueError("更换工作分支前须保全未交付修改：" + name)
            # abort 保留已有分支；新的准备 revision 使用另一名称。
            next_branch = "%s-follow-up-%s-%s" % (generated, delivery["pr"], task["_revision"])
            path = source.repository_path(base, name)
            if (source.git(path, "show-ref", "--verify", "--quiet", "refs/heads/" + next_branch,
                           check=False).returncode == 0 or remote_head(path, "origin", next_branch)):
                raise ValueError("补修工作分支已存在，不能自动采用：" + name)
        follow_ups[name] = {"pr": delivery["pr"], "branch": next_branch, "head": observed["head"]}
    if project_rules.scan_sensitive(project_rules.load_admission(station=base), json.dumps(request, ensure_ascii=False)):
        raise ValueError("返工输入包含敏感内容")
    result = {"schema_version": 1, "issue_key": issue, "run_id": run_id, "revision": task["_revision"],
              "task_digest": baseline.digest(raw(task)), "request": copy.deepcopy(request), "sources": before,
              "remote_work": remote, "added_entries": entries, "catalog_digest": baseline.digest(catalog)}
    if follow_ups:
        result["follow_ups"] = follow_ups
    if withdrawn or cross_checks:
        from workflow import jira_tests
        relevant = {key: set(names) for key, names in dependencies.items() if key in cross_checks or set(names) & withdrawals.keys()}
        for key, names in cross_checks.items():
            relevant.setdefault(key, set()).update(names)
        result["jira_test_coverage"] = jira_tests.plan_test_coverage(model["items"], relevant)
    if withdrawn:
        result.update(withdrawn=withdrawn, quality_revision=quality_state["revision"],
                      prepared_at=prepared_at or datetime.now(timezone.utc).isoformat())
    result["digest"] = baseline.digest(result)
    return result


def original_sources(base, task, prepared, operation):
    """恢复时只接受本操作登记的工作分支变化。"""
    current = sources(base, task["engineering_baseline"])
    for name in prepared.get("follow_ups", {}):
        step = operation["steps"].get("follow-up-branch:" + name)
        if step and current[name] == dict(prepared["sources"][name], branch=step["expected"]["branch"]):
            current[name] = prepared["sources"][name]
    return current


def prepare_follow_up_branch(base, name, original, target, operation):
    path = source.repository_path(base, name)
    branch, head = target["branch"], target["head"]
    ref = "refs/heads/" + branch
    step_name = "follow-up-branch:" + name
    exists = source.git(path, "rev-parse", "--verify", ref, check=False)
    if remote_head(path, "origin", branch):
        raise ValueError("补修远端分支已存在：" + name)
    if not exists.returncode and (step_name not in operation["steps"] or exists.stdout.strip() != head):
        raise ValueError("补修本地分支已存在或 Head 已变化：" + name)
    source.require_clean(path)
    operations.intent(base, operation, step_name, original, {"branch": branch, "head": head})
    if exists.returncode:
        source.git(path, "branch", branch, head)
    source.git(path, "checkout", branch)
    if (source.git(path, "branch", "--show-current").stdout.strip() != branch
            or source.git(path, "rev-parse", "HEAD").stdout.strip() != head):
        raise ValueError("补修工作分支回读不一致：" + name)
    operations.receipt(base, operation, step_name, {"branch": branch, "head": head})


def require_remote_work(base, task, prepared):
    for name, binding in task["task_repositories"].items():
        if remote_head(source.repository_path(base, name), "origin", binding["work_branch"]) != prepared["remote_work"][name]:
            raise ValueError("返工期间原仓远端工作分支变化，保留现场")


def require_unchanged_preparation(base, task, prepared, operation):
    if baseline.digest(raw(task)) != prepared["task_digest"] or original_sources(base, task, prepared, operation) != prepared["sources"]:
        raise ValueError("返工恢复前原任务或源码已变化，保留现场")
    _, _, catalog = project(base)
    if baseline.digest(catalog) != prepared["catalog_digest"]:
        raise ValueError("项目仓库配置已变化")
    return catalog


def write_expected_current(base, task, step):
    if step["before"] != raw(task) or step["receipt"] is not None:
        raise ValueError("返工写入意图与当前任务不一致")
    updated = dict(step["expected"], _revision=task["_revision"])
    task_store.write_task(base, updated)
    readback = task_store.read_task(base, task["issue_key"])
    if raw(readback) != step["expected"]:
        raise ValueError("返工 current 回读不一致")
    return readback


def finish_current(base, task, operation):
    current = operation["steps"]["current"]
    boundary = operation["steps"].get("evidence_boundary")
    if raw(task) == current["expected"]:
        operations.receipt(base, operation, "current", {"revision": task["_revision"]})
        if task["history"][-1].get("evidence_boundary_pending"):
            if boundary is None:
                expected = raw(task)
                event = expected["history"][-1]
                event.pop("evidence_boundary_pending")
                event["ts"] = datetime.now(timezone.utc).isoformat()
                boundary = operations.intent(base, operation, "evidence_boundary", raw(task), expected)
            task = write_expected_current(base, task, boundary)
    if boundary is not None:
        if raw(task) != boundary["expected"]:
            raise ValueError("返工证据时间回读不一致")
        operations.receipt(base, operation, "evidence_boundary", {"revision": task["_revision"]})
    operations.finish(base, operation)
    return operation


def write_current(base, task, operation):
    step = operation["steps"]["current"]
    if task_store.withdrawn_repositories(step["expected"]):
        event = step["expected"]["history"][-1]
        event.pop("ts", None)
        event["evidence_boundary_pending"] = True
        operations.save(base, operation)
    return finish_current(base, write_expected_current(base, task, step), operation)


def current_written(task, operation):
    value = raw(task)
    return any(step and value == step["expected"] for step in
               (operation["steps"].get("current"), operation["steps"].get("evidence_boundary")))


def await_withdrawal_readback(base, operation):
    operation.update(phase="awaiting_withdrawal_readback", withdrawal_readback_after=datetime.now(timezone.utc).isoformat())
    operations.save(base, operation)
    return operation


def prune_item_dependencies(task):
    dependencies = task_store.active_item_dependencies(task)
    if dependencies:
        task["replan"]["item_dependencies"] = dependencies
    else:
        task["replan"].pop("item_dependencies", None)


def finish_withdrawal(base, task, operation, prepared, readbacks):
    step = operation["steps"]["current"]
    if step["before"] != raw(task) or step["receipt"] is not None:
        raise ValueError("撤回恢复意图与当前任务不一致")
    if operation["phase"] != "awaiting_withdrawal_readback":
        # 旧操作或提交中断后先建立新的回读边界；任何随本次恢复带入的材料均早于该边界。
        return await_withdrawal_readback(base, operation)
    if readbacks is None:
        return operation
    require_withdrawal_readback_times(prepared, readbacks, operation["withdrawal_readback_after"])
    operation["phase"] = "committing_withdrawal"
    operations.save(base, operation)
    require_unchanged_preparation(base, task, prepared, operation)
    require_remote_work(base, task, prepared)
    for name, entry in prepared["added_entries"].items():
        path = source.repository_path(base, name)
        source.identity(path, entry["origin"])
        source.require_clean(path)
        branch = task_store.generated_work_branch(base, task)
        if (source.git(path, "branch", "--show-current").stdout.strip() != branch
                or source.git(path, "rev-parse", "HEAD").stdout.strip() != entry["commit_sha"]
                or remote_head(path, "origin", entry["ref_name"]) != entry["commit_sha"]
                or remote_head(path, "origin", branch)):
            raise ValueError("等待撤回回读期间新增仓引用变化，保留现场：" + name)
    for name, target in prepared.get("follow_ups", {}).items():
        branch = target["branch"]
        if branch:
            path = source.repository_path(base, name)
            if source.git(path, "branch", "--show-current").stdout.strip() != branch or remote_head(path, "origin", branch):
                raise ValueError("等待撤回回读期间补修分支变化，保留现场：" + name)
    recheck_withdrawals(base, task, prepared, readbacks)
    updated = copy.deepcopy(step["expected"])
    prune_item_dependencies(updated)
    updated["history"][-1].update(withdrawal_readbacks=readbacks,
                                  withdrawal_readback_after=operation["withdrawal_readback_after"])
    step["expected"] = updated
    operations.save(base, operation)
    return write_current(base, task, operation)


def apply(base, issue, run_id, revision, operation_id, prepared, decision_ref, withdrawal_readbacks=None):
    baseline.text(decision_ref, "decision_ref")
    with task_store.task_state_lock(base):
        task = task_store.check_expected_run(base, issue, run_id)
        if not isinstance(prepared, dict) or prepared.get("digest") != baseline.digest({k: v for k, v in prepared.items() if k != "digest"}):
            raise ValueError("返工准备摘要无效")
        if prepared.get("run_id") != run_id or prepared.get("issue_key") != issue or prepared.get("revision") != revision:
            raise ValueError("返工准备不属于当前任务、run 或请求 revision")
        request = {"prepared": prepared, "decision_ref": decision_ref}
        if project_rules.scan_sensitive(project_rules.load_admission(station=base), json.dumps([request, withdrawal_readbacks], ensure_ascii=False)):
            raise ValueError("返工确认包含敏感内容")
        prior = operations.read(base)
        recovering = prior and prior["operation_id"] == operation_id
        if not recovering:
            if prepared.get("withdrawn") and "prepared_at" not in prepared:
                raise ValueError("撤回材料缺少实际准备时间，请重新 prepare")
            if prepare(base, issue, run_id, prepared["request"], prepared_at=prepared.get("prepared_at")) != prepared:
                raise ValueError("返工准备后事实已变化，请一次重新核对全部差异")
            if withdrawal_readbacks is not None:
                require_withdrawal_readback_times(prepared, withdrawal_readbacks)
                recheck_withdrawals(base, task, prepared, withdrawal_readbacks)
        operation = operations.begin(base, "replan", operation_id, revision, request, run_id)
        if operation["status"] == "done":
            return operation
        if operation.get("aborting"):
            raise ValueError("本操作已进入 abort，只能恢复 abort")
        if task.get("archive_ref") or task.get("outcome") != "in_progress":
            raise ValueError("不能返工已归档或结束的任务")
        step = operation["steps"].get("current")
        if current_written(task, operation):
            return finish_current(base, task, operation)
        if step and prepared.get("withdrawn"):
            return finish_withdrawal(base, task, operation, prepared, withdrawal_readbacks)
        catalog = require_unchanged_preparation(base, task, prepared, operation)
        if withdrawal_readbacks is not None and not prepared.get("withdrawn"):
            raise ValueError("没有待撤回仓，不能提供撤回回读")
        from workflow.authorization import revoke_authorization
        operations.intent(base, operation, "revoke", {}, {"reason": "task_replan"})
        revoke_authorization(base, issue, "task_replan")
        operations.receipt(base, operation, "revoke", {"revoked": True})
        additions = prepared["added_entries"]
        value = (baseline.append_repositories(task["engineering_baseline"], additions, decision_ref)
                 if additions else task["engineering_baseline"])
        if additions:
            source.prepare_repositories(base, catalog, sorted(additions), operation)
            for name, entry in additions.items():
                current_ref = source.git(source.repository_path(base, name), "rev-parse", "refs/remotes/origin/" + entry["ref_name"]).stdout.strip()
                if current_ref != entry["commit_sha"]:
                    raise ValueError("下载期间新增仓目标引用变化，请保留现场重新核对")
            # 仅检出新增仓，不触碰原仓 dirty 工作区。
            pending_checkout = {name: entry for name, entry in additions.items()
                                if "replan-branch:" + name not in operation["steps"]}
            if pending_checkout:
                subset = baseline.freeze({"id": "replan-additions", "revision": 1, "repositories": sorted(pending_checkout)}, catalog,
                    {name: dict(entry, verification="verified") for name, entry in pending_checkout.items()}, {"run_id": run_id})
                source.checkout_baseline(base, subset, operation)
        updated = raw(task)
        updated["engineering_baseline"] = value
        generated = task_store.generated_work_branch(base, task)
        for name, entry in additions.items():
            path = source.repository_path(base, name)
            branch_step = "replan-branch:" + name
            record = operation["steps"].get(branch_step)
            if record is None:
                if source.git(path, "show-ref", "--verify", "--quiet", "refs/heads/" + generated, check=False).returncode == 0:
                    raise ValueError("新增仓本地工作分支已存在，不能自动复用")
                if remote_head(path, "origin", generated):
                    raise ValueError("新增仓远端工作分支已存在")
                record = operations.intent(base, operation, branch_step, {}, {"head": entry["commit_sha"], "branch": generated})
            source.require_clean(path)
            found = source.git(path, "rev-parse", "--verify", "refs/heads/" + generated, check=False)
            if found.returncode:
                source.git(path, "branch", generated, entry["commit_sha"])
            elif found.stdout.strip() != entry["commit_sha"]:
                raise ValueError("恢复工作分支 Head 已变化")
            source.git(path, "checkout", generated)
            if source.git(path, "rev-parse", "HEAD").stdout.strip() != entry["commit_sha"]:
                raise ValueError("新增工作分支回读不一致")
            operations.receipt(base, operation, branch_step, record["expected"])
            row = prepared["request"]["additions"][name]
            updated["task_repositories"][name] = baseline.task_repository(value, name, generated, entry["ref_name"], row["scope"], row["verification"])
            updated.get("retained_repositories", {}).pop(name, None)
        for name, row in prepared["request"]["repositories"].items():
            updated["task_repositories"][name].update(approved_scope=row["scope"], verification_method=row["verification"])
        for name, target in prepared.get("follow_ups", {}).items():
            binding = updated["task_repositories"][name]
            if target["branch"]:
                prepare_follow_up_branch(base, name, prepared["sources"][name], target, operation)
                binding["work_branch"] = target["branch"]
            observation = binding.get("observation") or {}
            observation.update(results={"pull_request": None, "ci": None}, follow_up_after_pr=target["pr"])
            binding["observation"] = observation
        updated["facts"].update(prepared["request"]["facts"])
        updated.update(stage="design_review", pending=None)
        previous_impacts = task.get("replan", {}).get("item_revisions", {})
        impacts = dict(previous_impacts, **{key: prepared["digest"] for key in prepared["request"]["impact"]["items"]})
        updated["replan"] = {"operation_id": operation_id, "decision_ref": decision_ref, "digest": prepared["digest"],
                              "sources": prepared["sources"], "remote_work": {
                                  name: None if prepared.get("follow_ups", {}).get(name, {}).get("branch") else head
                                  for name, head in prepared["remote_work"].items()
                              }, "item_revisions": impacts}
        dependencies = task_store.active_item_dependencies(task)
        dependencies.update(prepared["request"]["impact"].get("cross_repository_checks", {}))
        if dependencies:
            updated["replan"]["item_dependencies"] = dependencies
        event = {"event": "replan", "operation_id": operation_id, "decision_ref": decision_ref,
                 "before_plan": copy.deepcopy(task["facts"]), "request": prepared["request"],
                 "before_baseline": task["engineering_baseline"]["digest"], "after_baseline": value["digest"]}
        if "jira_test_coverage" in prepared:
            event["jira_test_coverage"] = prepared["jira_test_coverage"]
        if prepared.get("withdrawn"):
            event["withdrawn"] = prepared["withdrawn"]
            if "prepared_at" in prepared:
                event["withdrawal_prepared_at"] = prepared["prepared_at"]
            for name in event["withdrawn"]:
                del updated["task_repositories"][name]
        updated["history"].append(event)
        prune_item_dependencies(updated)
        if original_sources(base, task, prepared, operation) != prepared["sources"]:
            raise ValueError("增仓期间原源码变化，保留原任务并等待核对")
        require_remote_work(base, task, prepared)
        if step:
            previous_event = step["expected"]["history"][-1]
            for key in ("ts", "evidence_boundary_pending"):
                if key in previous_event:
                    event[key] = previous_event[key]
        operations.intent(base, operation, "current", raw(task), updated)
        if prepared.get("withdrawn"):
            return await_withdrawal_readback(base, operation)
        return write_current(base, task, operation)


def abort(base, issue, run_id, operation_id, decision_ref):
    """只终止修订意图，保留源码，旧授权不复活；部分仓库归属留给清理预检。"""
    baseline.text(decision_ref, "decision_ref")
    with task_store.task_state_lock(base):
        task = task_store.check_expected_run(base, issue, run_id)
        operation = operations.read(base)
        if not operation or operation["kind"] != "replan" or operation["operation_id"] != operation_id or operation["run_id"] != run_id:
            raise ValueError("只能放弃当前 run 的原返工操作")
        if operation["status"] == "done":
            if operation.get("outcome") == "aborted":
                if operation.get("abort_decision_ref") != decision_ref:
                    raise ValueError("同一 abort 不能更换确认来源")
                return operation
            raise ValueError("返工已完成；请重新 prepare，不能回滚已生效方案")
        if task.get("archive_ref") or task.get("outcome") != "in_progress":
            raise ValueError("不能放弃已结束任务的返工操作")
        if operation.get("aborting") and operation.get("abort_decision_ref") != decision_ref:
            raise ValueError("必须恢复原 abort 确认")
        if current_written(task, operation):
            raise ValueError("新方案已写入，须恢复 apply 完成回执，不得倒退")
        from workflow.authorization import revoke_authorization
        revoke_authorization(base, issue, "task_replan")
        operation["aborting"] = True
        operation["abort_decision_ref"] = decision_ref
        operations.save(base, operation)
        preserved = copy.deepcopy(task.get("replan_preserved", {}))
        retained = copy.deepcopy(task.get("retained_repositories", {}))
        for name, entry in operation["request"]["prepared"]["added_entries"].items():
            path = source.repository_path(base, name)
            if path.exists():
                source.identity(path, entry["origin"])
                head = source.git(path, "rev-parse", "HEAD").stdout.strip()
                branch = source.git(path, "branch", "--show-current").stdout.strip()
                preserved[name] = {"fingerprint": quality.git_revision(path), "origin": entry["origin"]}
                retained[name] = {"head": head, "branch": branch}
        prepared = operation["request"]["prepared"]
        for name in prepared.get("follow_ups", {}):
            branch_step = operation["steps"].get("follow-up-branch:" + name)
            if branch_step is None:
                continue
            path = source.repository_path(base, name)
            row = source.inspect(base, task["engineering_baseline"])[name]
            before, after = branch_step["before"], branch_step["expected"]
            if row["branch"] == after["branch"]:
                if row["dirty"] or row["head"] != after["head"]:
                    raise ValueError("补修分支出现新成果，保留现场并核对：" + name)
                if source.git(path, "rev-parse", "refs/heads/" + before["branch"]).stdout.strip() != before["head"]:
                    raise ValueError("原工作分支已变化：" + name)
                source.git(path, "checkout", before["branch"])
            elif row["branch"] != before["branch"] or row["head"] != before["head"]:
                raise ValueError("补修分支现场已变化：" + name)
        event = {"event": "replan_aborted", "operation_id": operation_id, "decision_ref": decision_ref}
        if not any(h.get("event") == "replan_aborted" and h.get("operation_id") == operation_id for h in task["history"]):
            task.update(replan_preserved=preserved, retained_repositories=retained, stage="design_review", pending=None)
            task["history"].append(event)
            task.pop("repositories", None)
            task_store.write_task(base, task)
        else:
            if task.get("replan_preserved") != preserved or task.get("retained_repositories") != retained:
                raise ValueError("abort 写入后保留源码发生变化，不能冒充同一回执")
        for step in operation["steps"].values():
            if step["receipt"] is None:
                step["receipt"] = {"aborted": True, "disposition": "preserved_without_execution_confirmation"}
        operation["outcome"] = "aborted"
        operation["abort_decision_ref"] = decision_ref
        operations.finish(base, operation)
        return operation

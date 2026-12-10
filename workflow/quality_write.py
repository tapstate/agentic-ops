"""Jira 评论写入的本地意图/回执/回读账本；外部调用由原生工具负责。"""
from workflow import jira_literal_html, quality, task_store
import json
import re


STATE_FILE = re.compile(r"quality-[0-9a-f]{24}\.json$")


def snapshot(model, rules, ctx, checkpoint=None, *, check_artifacts=True):
    if checkpoint:
        view = quality.checkpoint_view(model, checkpoint, rules, ctx, check_artifacts=check_artifacts)
        return quality.digest([view["digest"], view["decision"], view["reviewed"]])
    return quality.digest({"items": model["items"], "checkpoints": model["checkpoints"],
                           "verification": model.get("verification", {}),
                           "context": quality.evidence_context_facts(ctx), "rules": rules})


def publication_decision_snapshot(view, body, ctx):
    facts = [view["digest"], view["decision"], view["reviewed"]]
    if ctx.get("execution_evidence_version", 7) >= 7:
        facts.append(body)
    return quality.digest(facts)


def publication_executions(item, ctx, evidence_id=None):
    plan, executions = item["plan"], item["executions"]
    version = ctx.get("execution_evidence_version", 6)
    if version >= 6 and plan["timing"] == "after_fix":
        live = ctx.get("repositories", {}).get(plan["repository"], {}).get("live_revision")
        if live and live != plan["target_revision"]:
            return []
    if version != 1:
        executions = quality.applicable_executions(plan, executions, ctx)
        return [entry for entry in executions if evidence_id is None or entry["id"] == evidence_id]
    if evidence_id:
        return [entry for entry in executions if entry["id"] == evidence_id]
    return [entry for entry in executions if all(entry[key] == plan[key] for key in
            ("case_ref", "case_version", "method", "repository", "target_revision"))]


def publication_materials(repositories, checkpoint, rules, ctx, *, check_artifacts):
    from workflow import verification

    for repo, entries in repositories:
        for kind in rules.get("verification_checkpoints", {}).get(checkpoint, []):
            if kind not in entries:
                continue
            entry = entries[kind]
            if ctx.get("execution_evidence_version", 3) >= 3 and (
                    repo not in ctx["repositories"] or verification.material_problems(
                        entry, repo, kind, ctx, rules, check_artifacts=check_artifacts, check_dispositions=False)):
                continue
            yield repo, kind, entry["data"]


def checkpoint_body(model, checkpoint, rules, ctx, *, check_artifacts=True):
    view = quality.checkpoint_view(model, checkpoint, rules, ctx, check_artifacts=check_artifacts)
    if not view["reviewed"]:
        raise ValueError("检查点尚未有效确认，不能生成已确认评论")
    if rules.get("comment_format") == "human-text-v3":
        return collaboration_summary(model, checkpoint, rules, ctx, view, check_artifacts=check_artifacts)
    if rules.get("comment_format") == "human-text-v2":
        return stage_summary(model, checkpoint, rules, ctx, view, check_artifacts=check_artifacts)
    if rules.get("comment_format") == "human-text-v1":
        decision = (view.get("decision") or {}).get("decision", {})
        facts = ctx["facts"]
        lines = ["%s：%s" % (ctx["issue_key"], view["handoff"]["title"]),
                 "处置：%s；%s" % (decision.get("outcome", "observed"), decision.get("reason", "已核验首轮执行事实"))]
        if any(decision.get(key) for key in ("follow_up", "owner", "deadline")):
            lines.append("检查点后续：%s；责任人：%s；期限：%s" % (
                decision.get("follow_up", "待确认"), decision.get("owner", "待确认"), decision.get("deadline", "待确认")))
        legacy_fields = (("problem_version", "本地问题版本"), ("problem_symptom", "问题现象"),
                           ("problem_branch", "问题分支"), ("reproduce_path", "复现路径"),
                           ("acceptance_criteria", "验收标准"), ("fix_plan", "修复方案"))
        for key, label in legacy_fields:
            if key == "fix_plan" and checkpoint == rules["checkpoints"][0]["id"]:
                continue
            if facts.get(key):
                if key == "fix_plan" and isinstance(facts[key], dict) and facts[key].get("format") == "structured-v1":
                    plan = facts[key]
                    lines.append("修复方案：结构化方案 structured-v1")
                    lines.extend("问题 %s：%s（来源：%s）" % (item.get("id", "?"), item.get("text", "待补充"), item.get("source_ref", "待补充"))
                                 for item in plan.get("problem_statements", []) if isinstance(item, dict))
                    lines.extend("根因假设 %s：覆盖 %s；状态 %s" % (item.get("id", "?"), "、".join(item.get("explains", [])), item.get("status", "待补充"))
                                 for item in plan.get("hypotheses", []) if isinstance(item, dict))
                    if plan.get("blocking_inputs"):
                        lines.append("仍缺输入：" + "；".join(str(item.get("request", "待补充")) for item in plan["blocking_inputs"] if isinstance(item, dict)))
                    lines.extend("Test 关联意图：验收项 %s，%s" % (item.get("item_id", "?"), item.get("case_status", "待补充"))
                                 for item in plan.get("test_links", []) if isinstance(item, dict))
                    lines.append("回滚：%s" % plan.get("rollback", "待补充"))
                else:
                    lines.append("%s：%s" % (label, facts[key]))
        # 保留既有缺陷正文；项目新增的方案事实完整输出，不在 Q1 提前发布方案。
        checkpoints = [point["id"] for point in rules["checkpoints"]]
        if checkpoints.index(checkpoint) >= checkpoints.index(rules["selection_checkpoint"]):
            rendered = {key for key, _ in legacy_fields}
            for key in rules.get("plan_fact_keys", []):
                if key not in rendered and key in facts:
                    lines.append("方案事实 %s：%s" % (key, json.dumps(facts[key], ensure_ascii=False, sort_keys=True)))
                    rendered.add(key)
        plan = facts.get("issue_version_plan", {})
        if plan.get("primary_branch"):
            lines.append("实施分支：%s" % plan["primary_branch"])
        if plan.get("sync_status") == "pending":
            lines.append("本地确认版本与 Jira 初始值存在差异；字段是否已同步以最新回读为准。")
        if plan.get("release_follow_up"):
            lines.append("后续：%s" % plan["release_follow_up"])
        for key, item in model["items"].items():
            selected = item["plan"]
            due = key in view["due"] or (view.get("mode") == "automatic" and selected["timing"] == "after_fix")
            if not due and checkpoint == rules["checkpoints"][0]["id"]:
                continue
            disposition = ((item.get("decision") or {}).get("decision", {}) if due else {})
            lines.append("验证 %s：%s；版本 %s；处置 %s；%s" % (
                selected["case_ref"], selected["method"], selected["target_revision"],
                disposition.get("outcome", "待验收"), disposition.get("reason", "")))
            assessment = quality.item_view(item, rules, ctx).get("jira_status")
            if assessment:
                lines.append("Jira 状态判定：%s；来源：%s；仅表示关联联调条件，本地旧报告不证明当前代码。" % (
                    "满足" if assessment["passed"] else "未满足", assessment.get("source_ref", "待回读")))
            executions = []
            if due:
                evidence_id = disposition.get("evidence_id") if view.get("mode") != "automatic" else None
                executions = publication_executions(item, ctx, evidence_id)
            for execution in executions[-1:]:
                lines.append("结果：%s；版本：%s；证据：%s" % (
                    execution["raw_result"], execution["target_revision"], execution["source_ref"]))
            if disposition.get("follow_up"):
                lines.append("后续：%s；责任人：%s；期限：%s" % (
                    disposition["follow_up"], disposition.get("owner", "待确认"), disposition.get("deadline", "待确认")))
        lines.append("记录：AO-" + quality.digest([ctx["issue_key"], ctx["run_id"], checkpoint, view["digest"]])[:20])
        for repo, kind, material in publication_materials(
            model.get("verification", {}).items(), checkpoint, rules, ctx, check_artifacts=check_artifacts,
        ):
            lines.append("验证 %s / %s：代码 %s；来源 %s" %
                         (repo, kind, material["target_revision"], material["source_ref"]))
            for item in material.get("results", []):
                lines.append("范围 %s：%s；用例数 %s，失败 %s，错误 %s，跳过 %s；报告 %s；缺口处置 %s" %
                             (item["scope"], item["result"], item.get("tests", "未知"), item.get("failures", "未知"),
                              item.get("errors", "未知"), item.get("skipped", "未知"), item["report_ref"],
                              json.dumps(item.get("decision"), ensure_ascii=False) if item.get("decision") else "无"))
        return "\n\n".join(lines)
    fact_keys = list(rules.get("intake_fact_keys", ctx["facts"]))
    if checkpoint != rules["checkpoints"][0]["id"]:
        fact_keys += rules.get("plan_fact_keys", [])
    facts = {k: v for k, v in ctx["facts"].items() if k in fact_keys}
    disposition = (view["decision"] or {}).get("decision")
    if view.get("mode") == "automatic":
        disposition = {"outcome": "observed", "reason": (view["decision"] or {}).get("reason"),
                       "basis": "已确认方案的全部修复后检查项在当前完整提交 SHA 上得到预期结果"}
    lines = ["%s / %s：%s" % (ctx["issue_key"], ctx["run_id"], view["handoff"]["title"]),
             "任务事实：" + json.dumps(facts, ensure_ascii=False, sort_keys=True),
             "检查点处置：" + json.dumps(disposition, ensure_ascii=False, sort_keys=True)]
    for key, item in model["items"].items():
        if key in view["due"] or (view.get("mode") == "automatic" and item["plan"]["timing"] == "after_fix"):
            executions = item["executions"] if ctx.get("execution_evidence_version") == 1 else publication_executions(item, ctx)
            content = {"plan": item["plan"], "executions": executions, "decision": item["decision"]}
        elif checkpoint != rules["checkpoints"][0]["id"]:
            content = {"plan": quality.selection_plan(item["plan"], rules), "尚未到验收点": True}
        else:
            continue
        lines.append("检查项 %s：%s" % (key, json.dumps(content, ensure_ascii=False, sort_keys=True)))
    return "\n\n".join(lines)


def native_comment_request(record):
    """从已保存的 v1 意图派生载荷；仅首次 prepare_write 返回发送请求。"""
    body = jira_literal_html.literal_text(record["body"]) + "\n\n" + record["delivery_marker"]
    html = jira_literal_html.render(body)
    return {"site": record["site"], "issue_key": record["issue_key"],
            "body_format": "html", "body": html, "rest_body": {"body": jira_literal_html.to_adf(html)}}


def reduce(model, command, rules, ctx, *, check_artifacts=True):
    action, p = command["action"], command["payload"]
    records = model["publications"]
    if action == "publication_decision":
        cp = p["checkpoint"]
        view = quality.checkpoint_view(model, cp, rules, ctx, check_artifacts=check_artifacts)
        body = None
        if view["reviewed"]:
            try:
                body = checkpoint_body(model, cp, rules, ctx, check_artifacts=check_artifacts)
            except (KeyError, TypeError, ValueError, OSError):
                if ctx.get("execution_evidence_version", 7) >= 7:
                    raise
                # 无法重建旧素材时仍保留旧处置，并由当前报告要求重新评估。
        if not view["reviewed"] or p["snapshot"] != publication_decision_snapshot(view, body, ctx):
            raise ValueError("评论处置必须绑定当前有效确认")
        if any(r["status"] in ("intent", "unknown", "created") and not r.get("delivery_only")
               for r in records.values()):
            raise ValueError("检查点已有在途评论，先回读原操作")
        publication = records.get(p.get("publication_id"))
        if p.get("publication_id") and (not publication or publication["status"] != "verified"):
            raise ValueError("合并评论必须先完成远端回读")
        for record in records.values():
            if record.get("checkpoint") == cp and record["status"] in ("draft", "confirmed", "deferred"):
                record.update(status="not_required", reason=p["reason"], source_ref=p["source_ref"])
        model.setdefault("publication_decisions", {})[cp] = dict(p)
        model.setdefault("_publication_material_snapshots", {})[cp] = (
            publication_decision_snapshot(view, body, {}) if body is not None else None)
        return
    key = p["id"]
    if action == "draft":
        previous = records.get(key)
        if previous and previous["status"] in ("intent", "unknown", "created", "verified", "delivered"):
            raise ValueError("该草稿已准备发送或已发送，保留现场；不得覆盖")
        cp = p.get("checkpoint")
        if cp and p.get("delivery_only"):
            raise ValueError("检查点评论需要正文核验")
        if cp and p["body"] != checkpoint_body(model, cp, rules, ctx, check_artifacts=check_artifacts):
            raise ValueError("检查点评论必须使用 status 返回的完整 publication_body，不能省略已确认方案或风险")
        records[key] = {"body": p["body"], "status": "draft", "snapshot": snapshot(model, rules, ctx, cp, check_artifacts=check_artifacts),
                        "site": rules["jira"]["site"], "issue_key": ctx["issue_key"]}
        if cp:
            records[key]["checkpoint"] = cp
        if p.get("delivery_only"):
            records[key]["delivery_only"] = True
        records[key]["digest"] = quality.digest(records[key])
        return
    record = records.get(key)
    if not record:
        raise ValueError("草稿不存在")
    if action in ("confirm", "prepare_write"):
        if p["digest"] != record["digest"] or record["snapshot"] != snapshot(model, rules, ctx, record.get("checkpoint"), check_artifacts=check_artifacts):
            raise ValueError("草稿正文或质量事实已变化，需要重新生成并确认")
        cp = record.get("checkpoint")
        if (cp and ctx.get("execution_evidence_version") != 1
                and record["body"] != checkpoint_body(model, cp, rules, ctx, check_artifacts=check_artifacts)):
            raise ValueError("草稿正文与当前检查点执行证据不符，需要重新生成并确认")
        if action == "confirm":
            if record["status"] not in ("draft", "confirmed"):
                raise ValueError("草稿已进入发送流程")
            quality.check_proof(p["proof"])
            record["proof"] = p["proof"]
            record["status"] = "confirmed"
        else:
            if record["status"] != "confirmed":
                raise ValueError("只能准备已确认且尚未发送的草稿；未知结果不得重试")
            for other in records.values():
                if other is record:
                    continue
                if other["status"] in ("intent", "unknown", "created") and other["body"] == record["body"]:
                    raise ValueError("已有外部写入待核对，请先回读，不得并行重试")
                if other["body"] == record["body"] and (
                    other["status"] == "verified" or other["status"] == "delivered" and record.get("delivery_only")
                ):
                    raise ValueError("相同正文已有成功记录，不重复发送")
            record["operation_id"] = quality.digest([ctx["issue_key"], ctx["run_id"], key, record["digest"]])
            record["status"] = "intent"
            if p.get("takeover_snapshot"):
                record["author_account_id"] = p["takeover_snapshot"]["current_user"]["accountId"]
            if "comment_transport" in p:
                transport = p["comment_transport"]
                actor = transport["author_account_id"]
                if record.get("author_account_id", actor) != actor:
                    raise ValueError("评论发送用户与已回读接管用户不匹配")
                jira_literal_html.literal_text(record["body"])
                record.update(body_transport=transport["format"], author_account_id=actor,
                              delivery_marker="AgenticOps operation " + record["operation_id"])
    elif action in ("receipt", "readback"):
        if p["operation_id"] != record.get("operation_id"):
            raise ValueError("外部操作编号不匹配")
        if record["status"] not in ("intent", "unknown", "created", "deferred"):
            raise ValueError("操作未准备发送或已经回读完成")
        if action == "receipt":
            if p["result"] == "deferred" and (not p.get("reason") or record["status"] != "intent"):
                raise ValueError("deferred 只用于已知未写入的 intent，必须说明 reason；未知结果先回读")
            if record["status"] == "created":
                raise ValueError("已有评论回执，下一步只能回读确认")
            if p["result"] == "created":
                if not p.get("comment_id"):
                    raise ValueError("成功回执必须有远端评论 ID")
                record["comment_id"] = p["comment_id"]
            elif p.get("comment_id"):
                raise ValueError("不明回执不得声称已知评论 ID")
            record["status"] = p["result"]
            if p["result"] == "created" and record.get("delivery_only"):
                if not p.get("source_ref"):
                    raise ValueError("通知投递成功需要原生写入回执来源")
                record.update(status="delivered", source_ref=p["source_ref"])
            if p.get("reason"):
                record["reason"] = p["reason"]
        else:
            if any(p[k] != record[k] for k in ("site", "issue_key")):
                raise ValueError("回读站点或任务不匹配，保持待核对")
            if record.get("author_account_id") and p.get("author_account_id") != record["author_account_id"]:
                raise ValueError("回读评论作者与原 Jira 登录用户不匹配")
            if record.get("comment_id") and p["comment_id"] != record["comment_id"]:
                raise ValueError("回读评论 ID 与回执不匹配")
            representation = p.get("body_representation", "exact-text")
            if record.get("body_transport") == "literal-html-v1":
                request = native_comment_request(record)
                if representation == "literal-html-v1":
                    matches = jira_literal_html.document(request["body"]) == jira_literal_html.document(p["body"])
                elif representation == "literal-adf-v1":
                    matches = quality.digest(request["rest_body"]["body"]) == quality.digest(p["body"])
                else:
                    raise ValueError("原操作需要原生 HTML 或 ADF 回读，保持待核对，不得重发")
                if not matches:
                    raise ValueError("回读结构、完整正文或操作编号不匹配，保持待核对，不得重发")
            elif (representation in ("literal-html-v1", "literal-adf-v1") or not isinstance(p["body"], str)
                  or not body_matches(record["body"], p["body"], representation)):
                raise ValueError("回读正文不匹配，保持待核对，不得重发")
            record.update(status="delivered" if record.get("delivery_only") else "verified",
                          comment_id=p["comment_id"], source_ref=p["source_ref"])
    else:
        raise ValueError("未知质量操作")


def canonical_text(body):
    """仅规范化换行与行尾空白；不猜测 Markdown 转义、不忽略正文差异。"""
    return "\n".join(line.rstrip() for line in body.replace("\r\n", "\n").split("\n")).strip()


def body_matches(expected, actual, representation="exact-text"):
    """只允许经核验的字面文本转换；原文反斜杠、链接和代码不解码。"""
    expected, actual = canonical_text(expected), canonical_text(actual)
    if expected == actual:
        return True
    if representation != "literal-markdown-v1":
        return False
    # Jira Markdown 回读会为字面 [, ], _, * 和 ~ 加反斜杠。
    # 向前逐字符匹配而非反转义，保留原文已有反斜杠及所有其它差异。
    index = 0
    for char in expected:
        if char in "[]_*~" and actual[index:index + 2] == "\\" + char:
            index += 2
        elif actual[index:index + 1] == char:
            index += 1
        else:
            return False
    return index == len(actual)


def stage_summary(model, checkpoint, rules, ctx, view, *, check_artifacts=True):
    """评论只承载阶段结论；方案及修复正文分别回填 Jira 专用字段。"""
    decision = (view.get("decision") or {}).get("decision", {})
    lines = ["%s：%s" % (ctx["issue_key"], view["handoff"]["title"]),
             "处置：%s；%s" % (decision.get("outcome", "observed"),
                                  decision.get("reason", "已核验首轮执行事实"))]
    from workflow import repair_delivery
    follow_up = repair_delivery.previous_line(ctx)
    if checkpoint == rules["selection_checkpoint"] and not follow_up:
        lines.append("实施方案：写入 Issue Analysis 后回读核验；本评论不代替字段同步。")
    if checkpoint == rules.get("tests_passed", {}).get("checkpoint") and not follow_up:
        lines.append("修复总结：写入 Fix Details 后回读核验；本评论不代替字段同步。")
    for repo, binding in sorted(ctx.get("repositories", {}).items()):
        lines.append("仓库 %s；版本 %s" % (repo, binding.get("live_revision", binding.get("base_sha", "待核验"))))
        lines.append("接续来源：工作分支 %s；目标分支 %s；历史基线 %s；GitHub 分支/PR 需原生回读核验" % (
            binding.get("work_branch") or "待补齐", binding.get("base_branch") or "待补齐",
            binding.get("base_sha") or "待补齐"))
    for key, item in model["items"].items():
        plan = item["plan"]
        due = key in view["due"] or (view.get("mode") == "automatic" and plan["timing"] == "after_fix")
        if not due:
            continue
        disposition = (item.get("decision") or {}).get("decision", {})
        lines.append("验证 %s：%s；版本 %s；处置 %s；%s" % (
            plan["case_ref"], plan["method"], plan["target_revision"],
            disposition.get("outcome", "待验收"), disposition.get("reason", "")))
        evidence_id = disposition.get("evidence_id")
        if ctx.get("execution_evidence_version") != 1 and view.get("mode") == "automatic":
            evidence_id = None
        executions = publication_executions(item, ctx, evidence_id)
        for execution in executions[-1:]:
            lines.append("结果：%s；版本：%s；证据：%s" % (
                execution["raw_result"], execution["target_revision"], execution["source_ref"]))
        assessment = quality.item_view(item, rules, ctx).get("jira_status")
        if assessment:
            lines.append("Jira 状态判定：%s；来源：%s" % (
                "满足" if assessment["passed"] else "未满足", assessment.get("source_ref", "待回读")))
        _follow_up(lines, disposition)
    for repo, kind, material in publication_materials(
        sorted(model.get("verification", {}).items()), checkpoint, rules, ctx, check_artifacts=check_artifacts,
    ):
        lines.append("验证 %s / %s；版本 %s；证据 %s" % (
            repo, kind, material["target_revision"], material["source_ref"]))
        for result in material.get("results", []):
            lines.append("范围 %s：%s；用例/失败/错误/跳过计数 %s/%s/%s/%s；报告 %s" % (
                result["scope"], result["result"], result.get("tests", "未知"), result.get("failures", "未知"),
                result.get("errors", "未知"), result.get("skipped", "未知"), result["report_ref"]))
            risk = result.get("decision") or {}
            if risk:
                lines.append("缺口：%s；决定：%s" % (risk.get("uncovered", result["scope"]), risk.get("reason", "待核验")))
                _follow_up(lines, risk)
    _follow_up(lines, decision)
    lines.append("记录：AO-" + quality.digest([ctx["issue_key"], ctx["run_id"], checkpoint, view["digest"]])[:20])
    return "\n\n".join(lines)


def _follow_up(lines, decision):
    if any(decision.get(key) for key in ("follow_up", "owner", "deadline")):
        lines.append("后续：%s；责任人：%s；期限：%s" % (
            decision.get("follow_up", "待确认"), decision.get("owner", "待确认"), decision.get("deadline", "待确认")))


def jira_field_body(base, task, field):
    """为现有 Jira 采集包提供人读提议；不发送、不自动确认或覆盖字段。"""
    from workflow import repair_delivery
    if repair_delivery.previous_line(task):
        return None
    if field == "issue_analysis":
        facts = task.get("facts", {})
        plan = facts.get("implementation_plan") or facts.get("fix_plan")
        if not plan:
            return None
        labels = {"objective": "目标", "changes": "实施变更", "acceptance": "验收安排",
                  "risks": "风险", "rollback": "回滚", "scope_rationale": "范围依据",
                  "acceptance_mapping": "验收映射", "delivery_dependencies": "交付依赖",
                  "environment_readiness": "环境准备", "integration_tests": "集成测试",
                  "reference_implementations": "同类实现", "public_layer_design": "公共层设计",
                  "problem_statements": "问题", "hypotheses": "根因假设", "blocking_inputs": "待决输入",
                  "test_links": "测试关联", "repository": "仓库", "module": "模块", "reason": "依据",
                  "expected": "预期", "steps": "步骤", "executor": "执行人", "source_ref": "证据",
                  "scope": "范围", "method": "方式", "criterion": "验收条件", "case_ids": "用例",
                  "text": "说明", "status": "状态", "rationale": "依据", "depends_on": "依赖"}
        def render(value, label="实施方案", depth=0):
            prefix = "  " * depth
            if isinstance(value, dict):
                lines = [prefix + label + "："]
                for key, child in value.items():
                    lines.extend(render(child, labels.get(key, key), depth + 1))
                return lines
            if isinstance(value, list):
                lines = [prefix + label + "："]
                for index, child in enumerate(value, 1):
                    lines.extend(render(child, str(index), depth + 1))
                return lines
            return [prefix + label + "：" + str(value)]
        lines = render(plan)
        if facts.get("scope_boundary"):
            lines += render(facts["scope_boundary"], "范围边界")
        return "\n".join(lines)
    if field == "fix_details":
        rules, ctx = quality.config(base, task), quality.context(base, task)
        model = quality.replay(quality.load(base, task), ctx)
        return delivery_summary(model, rules or {}, ctx)
    return None


def delivery_summary(model, rules, ctx):
    """只渲染已有事实建议；技术解释由 Agent 核对 diff 后写入完整 proposals。"""
    from workflow import verification
    current_scope_only = bool(ctx.get("withdrawn_repositories"))
    lines = ["交付总结素材（需结合实际代码补全变更、作用及限制后形成完整正文）"]
    checkpoint = (rules.get("tests_passed") or {}).get("checkpoint")
    if checkpoint in {point["id"] for point in rules.get("checkpoints", [])}:
        view = quality.checkpoint_view(model, checkpoint, rules, ctx)
        outcome = quality.checkpoint_outcome(view)
        labels = {"accept": "验收通过", "rework": "返工", "defer": "延期",
                  "accept_risk": "接受风险", "not_applicable": "不适用", "observed": "事实记录"}
        status = labels.get(outcome, "待核验") if view["reviewed"] else "待核验"
        if view["reviewed"] and view["mode"] == "jira_status":
            status = "按关联 Test 状态接纳（不代表本地执行 PASS）"
        lines.append("验收处置：%s；检查点：%s" % (status, checkpoint))
        decision = (view.get("decision") or {}).get("decision", {})
        if decision and (view["reviewed"] or not current_scope_only):
            lines.append("记录处置%s：%s；%s" % (
                "" if view["reviewed"] else "（已失效或待核验）",
                decision["outcome"], decision["reason"]))
            _follow_up(lines, decision)
        lines.extend("验收待核验：%s" % problem for problem in view["problems"])
    else:
        lines.append("验收处置：待核验；项目未明确适用验收检查点，不能自动推导结论。")
    for repo, binding in sorted(ctx.get("repositories", {}).items()):
        lines.append("仓库：%s；当前代码：%s" % (repo, binding.get("live_revision") or "待核验"))
        for item in model["items"].values():
            plan = item["plan"]
            if plan["repository"] != repo:
                continue
            current = quality.item_view(item, rules, ctx)
            decision = (current.get("decision") or {}).get("decision", {})
            lines.append("检查项：%s；范围：%s；方式：%s；计划版本：%s" % (
                plan["case_ref"], plan["scope"], plan["method"], plan["target_revision"]))
            if "jira_status" in current:
                assessment = current["jira_status"]
                source_ref = assessment.get("source_ref") if assessment["fresh"] or not current_scope_only else None
                lines.append("关联 Test 状态：%s；来源：%s；状态接纳不改写执行事实。" % (
                    "满足" if current["selected"] and assessment["passed"] else "待核验",
                    source_ref or "待回读"))
            if current_scope_only and decision and not current["decision_valid"]:
                lines.append("检查项处置：待核验；历史确认已失效")
            else:
                lines.append("检查项处置：%s；%s" % (
                    decision.get("outcome", "未确认"),
                    "确认有效" if current["decision_valid"] else "未确认或确认已失效"))
            if decision and (current["decision_valid"] or not current_scope_only):
                lines.append("处置理由：%s" % decision["reason"])
                _follow_up(lines, decision)
            # 保存的执行是历史事实；只有有效处置选中的执行才是已确认依据。
            executions = publication_executions(item, ctx) if current_scope_only else item["executions"]
            for execution in executions:
                accepted_evidence = (current["decision_valid"] and
                                     decision.get("evidence_id") == execution["id"])
                lines.append("执行记录%s：%s；版本：%s；证据：%s；观察：%s" % (
                    "（当前处置依据）" if accepted_evidence else "（历史或未确认依据）",
                    execution["raw_result"], execution["target_revision"],
                    execution["source_ref"], execution["observation"]))
                if execution.get("nonexecution_reason"):
                    lines.append("未执行原因：%s" % execution["nonexecution_reason"])
            if item["executions"] and not executions:
                lines.append("尚无适用当前范围的本地执行记录。")
            elif not executions:
                lines.append("尚无本地执行记录；不能据此声明本地 PASS。")
        for kind, entry in sorted(model.get("verification", {}).get(repo, {}).items()):
            material = entry["data"]
            problems = verification.material_problems(entry, repo, kind, ctx, rules, check_dispositions=not current_scope_only)
            if problems and current_scope_only:
                lines.append("已有验证 %s：待核验或已失效" % kind)
                lines.extend("材料问题：%s" % problem for problem in problems)
                continue
            lines.append("已有验证 %s：%s；版本：%s；证据：%s" % (
                kind, "待核验或已失效" if problems else "材料核对有效（结果见下）",
                material["target_revision"], material["source_ref"]))
            lines.extend("材料问题：%s" % problem for problem in problems)
            for result in material.get("results", []):
                lines.append("范围：%s；原始结果：%s；报告：%s；用例/失败/错误/跳过：%s/%s/%s/%s" % (
                    result["scope"], result["result"], result["report_ref"],
                    result.get("tests", "未知"), result.get("failures", "未知"),
                    result.get("errors", "未知"), result.get("skipped", "未知")))
                if result.get("nonexecution_reason"):
                    lines.append("未执行原因：%s" % result["nonexecution_reason"])
                risk = result.get("decision") or {}
                if risk:
                    lines.append("缺口及处置：%s；%s" % (risk["uncovered"], risk["reason"]))
                    _follow_up(lines, risk)
            for item in material.get("items", []):
                lines.append("审查项 %s：%s；%s；来源：%s" % (
                    item["id"], item["status"], item["reason"], item["source_ref"]))
                if item.get("verification_ref"):
                    lines.append("返工验证：%s" % item["verification_ref"])
                risk = item.get("decision") or {}
                if risk:
                    lines.append("审查缺口：%s；%s" % (risk["uncovered"], risk["reason"]))
                    _follow_up(lines, risk)
        for key, failure in ctx.get("failures", {}).items():
            if failure["repository"] == repo:
                lines.append("失败跟进 %s：%s；后续以当前失败记录为准。" % (key, failure["status"]))
    if not model["items"] and not model.get("verification"):
        lines.append("尚无验证材料；方案不代表实施或验收结果。")
    lines.append("已有材料不代表合入或发布；发布前复核当前代码、证据和远端原文，保留人工修改。")
    return "\n\n".join(lines)


def check_unresolved_runs(base, task, body):
    """reset 不抹去旧 run 的不明外部写入，避免恢复后再发一次。"""
    for path in task_store.task_directory(base, task["issue_key"]).glob("quality-*.json"):
        # 同一任务目录也保存 Agent 传给 quality.py 的输入文件，例如
        # quality-prepare-q1.json。它们不是质量状态日志，不能按状态契约解析。
        if not STATE_FILE.fullmatch(path.name):
            continue
        if path == quality.state_path(base, task):
            continue
        state = json.loads(path.read_text(encoding="utf-8"))
        quality.quality_contract.validate(state, "quality-state.schema.json")
        old = quality.replay(state)
        if any(r["status"] in ("intent", "unknown", "created") and r["body"] == body for r in old["publications"].values()):
            raise ValueError("旧 run 仍有外部写入结果待核对；保留旧记录并人工核对 Jira，不能重新发送")


def collaboration_summary(model, checkpoint, rules, ctx, view, *, check_artifacts=True):
    """提供简短事实素材；Agent 可合并成普通草稿，回读后关联多个确认。"""
    decision = (view.get("decision") or {}).get("decision", {})
    labels = {"accept": "已确认", "rework": "需要返工", "defer": "暂缓",
              "not_applicable": "不适用", "accept_risk": "接受已披露风险"}
    current_evidence = ctx.get("execution_evidence_version", 6) >= 6
    default_label = "已核验关联 Jira Test 状态" if current_evidence and view.get("mode") == "jira_status" else "已核验首轮执行事实"
    lines = [labels.get(decision.get("outcome"), default_label) + "：" +
             decision.get("reason", (view.get("decision") or {}).get("reason", "详见验证依据"))]
    for key, item in model["items"].items():
        if key not in view["due"] and not (view.get("mode") == "automatic" and item["plan"]["timing"] == "after_fix"):
            continue
        plan = item["plan"]
        assessment = quality.item_view(item, rules, ctx).get("jira_status") if current_evidence else None
        evidence_id = None
        if ctx.get("execution_evidence_version") != 1 and view.get("mode") != "automatic":
            evidence_id = (item.get("decision") or {}).get("decision", {}).get("evidence_id")
        executions = publication_executions(item, ctx, evidence_id)
        last = executions[-1] if executions else {}
        if assessment and assessment["passed"]:
            lines.append("%s：Jira Test %s 状态满足验收；依据：%s" % (
                plan["scope"], assessment["key"], assessment["source_ref"]))
            if not last:
                continue
        lines.append("%s：%s；依据：%s" % (plan["scope"], last.get("raw_result", "未执行"),
                                              last.get("source_ref", plan["case_ref"])))
        _follow_up(lines, (item.get("decision") or {}).get("decision", {}))
    for _, _, material in publication_materials(
        sorted(model.get("verification", {}).items()), checkpoint, rules, ctx, check_artifacts=check_artifacts,
    ):
        for result in material.get("results", []):
            lines.append("范围 %s：%s；用例/失败/错误/跳过 %s/%s/%s/%s；依据：%s" % (
                result["scope"], result["result"], result.get("tests", "未知"),
                result.get("failures", "未知"), result.get("errors", "未知"), result.get("skipped", "未知"), result["report_ref"]))
            risk = result.get("decision") or {}
            if risk:
                lines.append("覆盖限制：%s；处置：%s" % (risk.get("uncovered", result["scope"]), risk.get("reason", "待核验")))
                _follow_up(lines, risk)
    _follow_up(lines, decision)
    return "\n\n".join(lines)

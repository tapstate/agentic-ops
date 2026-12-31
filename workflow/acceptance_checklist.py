"""Read-only acceptance of managed runs and independently produced deliverables."""
from datetime import datetime, timezone
import json
from urllib.parse import urlsplit

from workflow import engineering_baseline, issue_routing, jira_tests, project_rules, quality, verification


QUALITY_ACTIONS = ('acceptance', 'tests_passed', 'pr_ready', 'delivery')
DELIVERABLES = {'code', 'repository_output', 'independent_output', 'artifact'}


def text(value):
    return isinstance(value, str) and bool(value.strip())


def commit(value):
    return isinstance(value, str) and quality.exact_commit(value)


def instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None or stamp > datetime.now(timezone.utc):
        raise ValueError('时间必须含时区且不能晚于当前时间')
    return stamp


def handoff_timestamp(value):
    if not text(value):
        return None
    try:
        instant(value)
    except ValueError:
        return None
    return value


def handoff_context(rules, snapshot=None, task=None):
    """Keep Jira observations, local run facts and effective review rules independent."""
    jira = None
    if snapshot is not None:
        fields = snapshot['issue']['fields']
        jira = {
            'source_ref': snapshot['source_ref'],
            'observed_at': handoff_timestamp(snapshot.get('observed_at')),
            'field_updated_at': handoff_timestamp(fields.get('updated')),
        }
        for label, field, key in (('status', 'status', 'name'), ('assignee_display_name', 'assignee', 'displayName')):
            row = fields.get(field)
            value = row.get(key) if isinstance(row, dict) else None
            jira[label] = value if text(value) else None
    return {
        'jira': jira,
        'local_run': {'run_id': task['run_id'], 'stage': task['stage'],
                      'takeover_version': task.get('facts', {}).get('agenticops_version')} if task is not None else None,
        'evaluation_rules': {'contract_revision': rules.get('contract_revision'), 'digest': quality.digest(rules)},
    }


def rows(source, key):
    value = source.get(key, [])
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError('%s 必须是对象数组' % key)
    return value


def definition(value, name):
    contract = json.loads((quality.quality_contract.ROOT / "quality-action.schema.json").read_text())
    quality.quality_contract.validate(value, contract["$defs"][name], contract)


def proof(value, digest, *, actor=None):
    if not isinstance(value, dict) or value.get('digest') != digest:
        return False
    try:
        record = value['proof']
        definition(record, 'proof')
        instant(record['at'])
        return actor is None or record['actor'] == actor
    except (ValueError, TypeError, KeyError):
        return False


def candidate_identity(row):
    return {key: row[key] for key in ('repository', 'work_branch', 'base_branch', 'base_sha', 'head_sha')}


def candidates(report, profile):
    result = {}
    pull_requests = set()
    for row in rows(report, 'repositories'):
        name = project_rules.repository_id(row['repository'])
        if name not in profile['repositories']['repositories']:
            raise ValueError('仓库未登记到当前项目：' + name)
        for field in ('base_branch', 'work_branch'):
            engineering_baseline.ref_name(row[field])
        if (not all(commit(row.get(key)) for key in ('base_sha', 'head_sha'))
                or not text(row.get('source_ref'))):
            raise ValueError('候选需要完整的目标/工作引用、SHA 和原生回读来源')
        key = '%s@%s' % (name, row['base_branch'])
        pr = row.get('pr') or {}
        number = pr.get('number')
        if 'delivery_target' in row:
            if type(number) is not int or number <= 0 or row['delivery_target'] != '%s#%s' % (key, number):
                raise ValueError('同仓同目标分支的交付项须明确绑定 PR 编号：' + key)
            key = row['delivery_target']
        if key in result:
            raise ValueError('候选修复线重复：' + key)
        if type(number) is int and number > 0:
            identity = name, number
            if identity in pull_requests:
                raise ValueError('同一 PR 不能重复登记为多个交付项：%s#%s' % identity)
            pull_requests.add(identity)
        result[key] = row
    return result


def primary_repositories(profile, status_rules):
    """仅按当前任务类型的外部交付配置筛选主仓，附属仓仍须逐项验收。"""
    catalog = profile['repositories']['repositories']
    merged = status_rules.get('attempts', {}).get('merged', {})
    if 'external_primary_domain' not in merged:
        return catalog.keys()
    domain = merged['external_primary_domain']
    if not text(domain):
        raise ValueError('外部主交付仓库领域配置无效')
    return {name for name, spec in catalog.items()
            if isinstance(spec.get('domains'), list) and domain in spec['domains']}


def conflicting_trees(stations):
    """同仓同一提交只能对应一棵树，包括直接快进至 PR Head 的合并。"""
    trees = {}
    for key, row in stations.items():
        pr = row.get('pr') or {}
        for revision, tree in ((row['base_sha'], row.get('base_tree')), (row['head_sha'], row.get('head_tree')),
                               (pr.get('head_sha'), pr.get('head_tree')), (pr.get('merge_sha'), pr.get('merge_tree'))):
            if commit(revision) and text(tree):
                by_tree = trees.setdefault((row['repository'], revision), {})
                by_tree.setdefault(tree, set()).add(key)
    return {key for by_tree in trees.values() if len(by_tree) > 1 for keys in by_tree.values() for key in keys}


def pr_matches(row):
    pr = row.get('pr') or {}
    url = urlsplit(pr.get('url', ''))
    number = pr.get('number')
    return (type(number) is int and number > 0 and url.scheme == 'https' and url.netloc == 'github.com'
            and url.path == '/%s/pull/%s' % (row['repository'], number)
            and pr.get('repository') == row['repository'] and pr.get('head_repository') == row['repository']
            and pr.get('base_ref') == row['base_branch'] and pr.get('head_ref') == row['work_branch']
            and pr.get('head_sha') == row['head_sha'] and text(pr.get('source_ref')))


def merge_revision(row):
    pr = row.get('pr') or {}
    if pr_matches(row) and pr.get('state') == 'MERGED' and commit(pr.get('merge_sha')):
        return pr['merge_sha']
    return None


def different_merge(row):
    pr = row.get('pr') or {}
    revision = merge_revision(row)
    return (revision and revision != row['head_sha'] and not (commit(pr.get('head_tree'))
            and pr.get('head_tree') == pr.get('merge_tree') and text(pr.get('tree_source_ref'))))


def merged_checks_confirmation(row, checks):
    jobs = rows(checks, 'jobs')
    names = {job.get('name') for job in jobs}
    if (checks.get('head_sha') != row['head_sha'] or checks.get('state') != 'SKIPPED'
            or type(checks.get('count')) is not int or checks['count'] != len(jobs)
            or len(names) != len(jobs) or not all(text(name) for name in names)
            or {job.get('conclusion') for job in jobs} != {'SUCCESS', 'SKIPPED'}
            or not text(checks.get('source_ref'))):
        return None
    pr = row['pr']
    return quality.digest([candidate_identity(row), pr['number'], pr['merge_sha'],
                           sorted(jobs, key=lambda job: job['name'])])


def check_pr(key, row, add, rules, owner):
    pr = row.get('pr') or {}
    if not pr_matches(row):
        add(key + ':pr', 'unknown', ('pr_ready', 'delivery'), '缺少与仓库、分支和 Head 对应的 PR 回读')
        return
    merged = pr.get('state') == 'MERGED'
    pre_delivery = ('delivery',) if merged else ('pr_ready', 'delivery')
    if pr.get('state') not in ('OPEN', 'MERGED') or type(pr.get('draft')) is not bool:
        add(key + ':state', 'blocked', pre_delivery, 'PR 当前状态不支持提审或交付')
    if rules.get('pr_ready', {}).get('require_all_pr_checks_success'):
        checks = pr.get('checks') or {}
        if (checks.get('head_sha') != row['head_sha'] or checks.get('state') != 'SUCCESS'
                or type(checks.get('count')) is not int or checks['count'] <= 0 or not text(checks.get('source_ref'))):
            digest = merged_checks_confirmation(row, checks) if merged and commit(pr.get('merge_sha')) else None
            if digest and owner and proof(pr.get('checks_confirmation'), digest, actor=owner):
                add(key + ':ci', 'reusable', pre_delivery, '经办人已确认该候选的条件跳过，原结果仍为 SKIPPED',
                    digest=digest)
            else:
                add(key + ':ci', 'blocked', pre_delivery, '缺少当前 PR Head 的完整 Checks 成功回读或适用的跳过决定',
                    **({'digest': digest} if digest else {}))
    summary = pr.get('verification_summary') or {}
    if not merged and (rules.get('verification_plan') or {}).get('case_coverage') and (summary.get('head_sha') != row['head_sha']
            or not text(summary.get('source_ref')) or not text(summary.get('coverage_ref'))):
        add(key + ':summary', 'unknown', pre_delivery, '缺少当前 Head 的 PR 测试场景与报告总结回读')
    review = pr.get('review') or {}
    if (not merged or pr.get('draft') is not False or not commit(pr.get('merge_sha'))
            or review.get('head_sha') != row['head_sha'] or review.get('state') != 'APPROVED'
            or not text(review.get('source_ref'))):
        add(key + ':merge', 'pending', ('delivery',), '尚无该修复线的审查和真实合并记录')


def expected_revision(criterion, row, output):
    if row:
        if criterion['kind'] == 'reproduction':
            return row['base_sha']
        return row['head_sha']
    return output.get('digest')


def tree_for_revision(row, revision, *, reproduction=False):
    if not row:
        return None, None
    if reproduction:
        return row.get('base_tree'), row.get('base_tree_source_ref')
    if revision == row['head_sha']:
        return row.get('head_tree'), row.get('tree_source_ref')
    native = row.get('pr') or {}
    if revision == native.get('merge_sha'):
        return native.get('merge_tree'), native.get('tree_source_ref')
    return None, None


def reuse_execution(criterion, observation, row, output, dependency_revisions, rules):
    if observation is None:
        return 'NOT_RUN', '缺少此验收项的执行报告'
    execution = observation['execution']
    raw = execution.get('raw_result')
    definition(execution, 'execution')
    observed_at = instant(execution['observed_at'])
    if execution.get('executed_at') and instant(execution['executed_at']) > observed_at:
        return 'UNKNOWN', '执行时间晚于报告回读时间'
    if execution['origin'] not in rules['methods'][criterion['method']]['origins']:
        return 'UNSUPPORTED_ORIGIN', '报告存在，当前项目无法采用该执行来源'
    if (execution['method'] != criterion['method'] or execution['case_ref'] != criterion['case_ref']
            or execution['case_version'] != criterion['case_version']
            or execution['repository'] != (row['repository'] if row else 'artifact')
            or execution['environment'] != criterion['environment']
            or execution.get('dependency_revisions', {}) != dependency_revisions):
        return 'STALE', '用例、方法、仓库、环境或依赖与当前验收项不同'
    revision = expected_revision(criterion, row, output)
    if execution['target_revision'] != revision:
        pr = (row or {}).get('pr') or {}
        if (not row or criterion['kind'] == 'reproduction' or not pr_matches(row)
                or pr.get('state') != 'MERGED' or not commit(pr.get('merge_sha'))
                or execution['target_revision'] != pr['merge_sha']):
            return 'STALE', '报告所测版本与当前候选不一致'
    if raw in ('SKIPPED', 'NOT_RUN', 'UNKNOWN'):
        return raw, '报告未证明该用例已实际通过'
    if execution['origin'] in ('local_maven', 'local_node', 'ci'):
        count = observation.get('counts', {})
        if (any(type(count.get(k)) is not int or count[k] < 0 for k in ('tests', 'failures', 'errors', 'skipped'))
                or not count['tests'] or count['errors'] or count['skipped']
                or count['failures'] != (1 if raw == 'FAIL' else 0)):
            return 'UNKNOWN', '实际报告计数不足以证明该用例的执行结果'
        if execution['origin'] == 'ci':
            ci = observation.get('ci') or {}
            checkout = ci.get('checkout_sha')
            tree, source = tree_for_revision(row, execution['target_revision'], reproduction=criterion['kind'] == 'reproduction')
            equivalent = (commit(tree) and ci.get('tested_tree') == tree
                          and text(source) and text(ci.get('checkout_ref')))
            if (not text(ci.get('run_ref')) or type(ci.get('attempt')) is not int or ci['attempt'] < 1
                    or ci.get('head_sha') != execution['target_revision']
                    or not commit(checkout) or not (checkout == ci['head_sha'] or equivalent)):
                return 'UNKNOWN', '缺少 CI run、attempt 或实际 checkout 核对'
    if criterion['kind'] == 'reproduction':
        return ('reusable', '') if raw == 'FAIL' and execution['failure_kind'] == 'assertion' else (
            'FAIL', '修复前未观测到预期业务断言失败')
    return ('reusable', '') if raw == 'PASS' and execution['failure_kind'] == 'none' else ('FAIL', '当前结果不满足通过条件')


def structured_verification(issue, scope, repository, row, dependencies, material, rules, add, *,
                            ci_source=None):
    """Reuse the configured proof of actual scope and case coverage, separately from Checks."""
    plan = rules.get('verification_plan')
    if not plan:
        return {}
    facts = (scope.get('verification_facts') or {}).get(repository, {})
    ctx = {'issue_key': issue, 'facts': facts, 'repositories': {row['repository']: {
        **candidate_identity(row), 'live_revision': row['head_sha']}}, 'failures': {}}
    ci_ctx = ctx
    if ci_source:
        pr_head, _ = ci_source
        ci_ctx = dict(ctx, repositories={pr_head['repository']: {
            **candidate_identity(pr_head), 'live_revision': pr_head['head_sha']}})
    plan_errors = verification.plan_problems(rules, ctx)
    if plan_errors:
        add(repository + ':verification_plan', 'pending', reason='；'.join(plan_errors))
        return {}
    supplied = (material or {}).get(repository, {})
    result = {}
    kinds = set(rules.get('pr_ready', {}).get('required_verification', [])) | set(plan['kinds'])
    for kind in ('local', 'ci'):
        if kind not in kinds:
            continue
        actions = QUALITY_ACTIONS if kind == 'local' else ('pr_ready', 'delivery')
        payload = supplied.get(kind)
        if not isinstance(payload, dict) or payload.get('kind') != kind or payload.get('repository') != row['repository']:
            add(repository + ':' + kind + '_evidence', 'pending', actions, '缺少对应的结构化实测报告')
            continue
        try:
            source = row
            revisions = dependencies
            evidence_ctx = ctx
            if kind == 'ci' and ci_source:
                source, revisions = ci_source
                evidence_ctx = ci_ctx
            if payload.get('dependency_revisions', {}) != revisions:
                raise ValueError('结构化报告的依赖仓版本不全或已变化')
            if kind == 'ci' and payload.get('run_status', 'observed') == 'observed':
                checkout = payload.get('checkout_sha')
                equivalent = (commit(checkout) and commit(source.get('head_tree'))
                              and payload.get('checkout_tree') == source['head_tree'] and text(source.get('tree_source_ref')))
                if checkout != source['head_sha'] and not equivalent:
                    raise ValueError('CI 实际 checkout 未绑定当前候选或经核实的相同树')
            verification.record(result, payload, evidence_ctx, rules)
            errors = verification.problems(result, evidence_ctx, [kind], rules)
            if errors:
                raise ValueError('；'.join(errors))
        except (ValueError, OSError, KeyError, TypeError) as error:
            add(repository + ':' + kind + '_evidence', 'blocked', actions, str(error))
            continue
        add(repository + ':' + kind + '_evidence', 'reusable', actions,
            '结构化实测报告符合当前版本和验证要求', source_ref=payload['source_ref'])
    return ctx, result, ci_ctx


def manual_coverage(rules, material, key, criteria, observations, confirmation_inputs, confirmations, owner, tests):
    from workflow import it_manual
    if not material or not it_manual.config(rules):
        return []
    ctx, model, _ = material
    if not any(it_manual.required(row, it_manual.config(rules)) for row in verification.plan_rows(rules, ctx)):
        return []
    repository = next(iter(ctx['repositories']))
    model['items'] = items = {}
    for case, criterion in criteria.items():
        if (criterion.get('target') != key or criterion['method'] != 'manual'
                or criterion['kind'] == 'reproduction' or case not in confirmation_inputs or not owner
                or not proof(confirmations.get(case), confirmation_inputs[case], actor=owner)):
            continue
        execution = observations[case]['execution']
        plan = {'id': case, 'method': 'manual', 'repository': repository, 'case_status': 'ready',
                'case_ref': criterion['case_ref'], 'case_version': criterion['case_version'],
                'checkpoint': jira_tests.acceptance_checkpoint(rules), 'timing': 'after_fix',
                'expected_result': 'PASS', 'target_revision': ctx['repositories'][repository]['live_revision']}
        item = {'plan': plan, 'plan_version': 1, 'executions': [execution]}
        item['selection'] = {'digest': quality.plan_digest(item, rules, ctx)}
        item['decision'] = {'digest': quality.item_digest(item, rules, ctx),
                            'decision': {'outcome': 'accept', 'evidence_id': execution['id']}}
        items[case] = item
    return it_manual.closure_problems(model, ctx, rules, current_tests={row['key']: row for row in tests})


def accepted_it(rules, key, material, criteria, confirmed):
    if not material:
        return False
    ctx, model, ci_ctx = material
    repository = next(iter(ctx['repositories']))
    revision = ctx['repositories'][repository]['live_revision']
    items = {}
    for case, criterion in criteria.items():
        if criterion.get('target') != key or criterion['kind'] == 'reproduction':
            continue
        if case not in confirmed:
            return False
        items[case] = {'plan': {'method': criterion['method'], 'scope': criterion.get('verification_scope'),
                                'timing': 'after_fix', 'expected_result': 'PASS',
                                'repository': repository, 'target_revision': revision},
                       'decision_valid': True, 'decision': {'decision': {'outcome': 'accept'}}}
    checkpoint = {'reviewed': True, 'outcome': 'accept', 'due': list(items)}
    report = {'items': items, 'checkpoints': {jira_tests.acceptance_checkpoint(rules): checkpoint}}
    return jira_tests.accepted_it(model, report, ctx, rules, ci_ctx=ci_ctx)


def external(base, issue, document):
    from workflow import jira_status
    snapshot = document['jira']
    profile = project_rules.load_profile(station=base)
    routing = issue_routing.resolve(profile, issue, snapshot)
    rules = quality.config(base, routing)
    contract = (rules or {}).get('external_acceptance')
    if not contract or contract.get('schema_version') != 1:
        raise ValueError('当前项目未配置外部成果验收')
    status_rules = jira_status.config(base, dict(routing, facts={'jira_routing': routing}))
    scope = document.get('scope') or {}
    output = scope.get('output') or {}
    kind = output.get('kind')
    expected = set(contract['required_criteria'].get(kind, []))
    stations = candidates(document, profile)
    ids = set(stations)
    checks = []

    def add(key, status, actions=QUALITY_ACTIONS, reason='', **facts):
        checks.append(dict(id=key, status=status, applies_to=list(actions), reason=reason, **facts))

    independent = kind == 'independent_output'
    output_evidence = independent or kind == 'artifact'
    declared = scope.get('delivery_targets')
    permitted = kind in DELIVERABLES and bool(expected)
    declared_valid = isinstance(declared, list) and all(text(key) for key in declared)
    declared_set = set(declared) if declared_valid else set()
    if (not permitted or not text(scope.get('intent')) or not text(scope.get('customer_impact'))
            or not text(scope.get('source_ref')) or not declared_valid or len(declared_set) != len(declared)
            or (independent and (ids or declared_set)) or (not independent and not declared_set)):
        add('scope', 'pending', reason='缺少适用产出、需求、客户影响或经确认的交付范围')
    if ids - declared_set:
        add('unplanned_candidate', 'blocked', reason='发现未纳入验收范围的候选')
    primary = primary_repositories(profile, status_rules)
    if stations and not any(stations[key]['repository'] in primary for key in ids & declared_set):
        add('primary_delivery', 'pending', ('delivery',), '缺少项目指定领域的主交付，辅助 PR 不能单独证明整单交付')
    for key in sorted(declared_set - ids):
        add(key + ':candidate', 'unknown', reason='缺少已承诺交付线的仓库、分支及候选 SHA')
    if output_evidence and (not text(output.get('source_ref')) or not commit(output.get('digest'))
                            or len(output['digest']) != 64 or (kind == 'artifact' and
                            (output.get('loaded_digest') != output['digest'] or not text(output.get('load_ref'))))):
        add('output', 'unknown', reason='缺少产物内容摘要或实际加载的产物回读')
    if kind == 'artifact' and not text(output.get('publication_ref')):
        add('publication', 'pending', ('delivery',), '缺少预期交付位置的产物回读')
    structured = {}
    owner = (snapshot['issue']['fields'].get('assignee') or {}).get('accountId')
    dependencies = {key: row['head_sha'] for key, row in stations.items()}
    delivery_revisions = {key: row['pr']['merge_sha'] for key, row in stations.items() if different_merge(row)}
    conflicts = conflicting_trees(stations)
    open_targets = set(declared_set - ids)
    for key, row in stations.items():
        unchanged = (kind == 'repository_output' and rules.get('allow_no_source_change_plan')
                     and row['head_sha'] == row['base_sha'] and row['work_branch'] == row['base_branch'])
        material = document.get('verification') or {}
        candidate = row
        supplied = material.get(key) or {}
        local = supplied.get('local') or {}
        ci = supplied.get('ci') or {}
        actual_merge = merge_revision(row)
        post_merge = actual_merge if actual_merge and local.get('target_revision') == actual_merge else None
        delivery_deps = {name: sha for name, sha in {**dependencies, **delivery_revisions}.items() if name != key}
        uses_actual_merge = bool((post_merge or delivery_revisions) and local
            and local.get('target_revision') == (post_merge or row['head_sha'])
            and local.get('dependency_revisions', {}) == delivery_deps
            and (key not in delivery_revisions or post_merge == delivery_revisions[key]))
        revisions = dependencies
        ci_source = None
        if uses_actual_merge:
            revisions = {**dependencies, **delivery_revisions}
            if post_merge:
                candidate = dict(row, head_sha=post_merge, head_tree=row['pr'].get('merge_tree'),
                                 tree_source_ref=row['pr'].get('tree_source_ref'))
            if ci.get('target_revision') == row['head_sha'] and (
                    candidate['head_sha'] != row['head_sha'] or ci.get('dependency_revisions', {}) != delivery_deps):
                ci_source = (row, {name: sha for name, sha in dependencies.items() if name != key})
        if key in conflicts:
            add(key + ':tree_conflict', 'blocked', reason='同一提交的树回读冲突，请核实基线、PR Head 和实际合并树')
            structured[key] = {}
        else:
            structured[key] = structured_verification(issue, scope, key, candidate,
                                                     {name: sha for name, sha in revisions.items() if name != key},
                                                     material, dict(rules, verification_plan=None) if unchanged else rules,
                                                     add, ci_source=ci_source)
        if delivery_revisions and not uses_actual_merge and not unchanged and rules.get('verification_plan'):
            add(key + ':merge_verification', 'pending', ('delivery',), '需核对实际合并版本的结构化验证报告')
        if unchanged:
            continue
        if row.get('target_contained') is not True or not text(row.get('target_check_ref')):
            add(key + ':source', 'unknown', ('pr_ready', 'delivery'), '需核对工作分支包含实际目标分支基线及影响')
        check_pr(key, row, add, rules, owner)
        if not pr_matches(row) or row['pr'].get('state') != 'MERGED':
            open_targets.add(key)

    scope_digest = quality.digest([snapshot['site'].rstrip('/'), routing['issue_id'], routing['issue_type_id'], scope, contract,
                                  {key: {k: r[k] for k in ('repository', 'work_branch', 'base_branch')}
                                   for key, r in stations.items()}])
    if not owner or not proof(document.get('scope_confirmation'), scope_digest, actor=owner):
        add('scope_confirmation', 'pending', reason='经办人需确认当前需求、验收标准与范围', digest=scope_digest)

    observations = {}
    for observation in rows(document, 'observations'):
        key = observation['criterion_id']
        if key in observations:
            raise ValueError('同一验收项应提供最新适用执行，不能提交互相冲突的结果：' + key)
        observations[key] = observation
    criteria = {}
    coverage = set()
    confirmation_inputs = {}
    for criterion in rows(scope, 'criteria'):
        key = criterion['id']
        target = criterion.get('target')
        group = criterion['kind']
        if (not text(key) or key in criteria or target not in declared_set | ids | {None} or not text(criterion.get('assertion'))
                or not text(criterion.get('environment')) or not text(criterion.get('case_ref'))
                or not text(criterion.get('case_version')) or criterion.get('method') not in rules['methods']
                or (target is None and not output_evidence) or (group == 'reproduction' and target is None)):
            raise ValueError('验收项需唯一且绑定适用仓库/产物、可核查断言、用例版本、方法和环境')
        criteria[key] = criterion
        coverage.add((target, group))
        row = stations.get(target)
        relevant = criterion.get('dependency_targets')
        if relevant is None:
            relevant = dependencies.keys() - {target}
        elif (not isinstance(relevant, list) or not all(text(name) for name in relevant)
              or set(relevant) - (declared_set - {target}) or not text(criterion.get('dependency_scope_ref'))):
            raise ValueError('收窄证据依赖需要可核对的来源和已纳入验收的目标')
        observation = observations.get(key)
        execution = (observation or {}).get('execution', {})
        affected_delivery = group != 'reproduction' and bool((set(relevant) | {target}) & delivery_revisions.keys())
        delivery_deps = {name: delivery_revisions.get(name, dependencies.get(name)) for name in relevant}
        executed_on_delivery = (affected_delivery and execution.get('dependency_revisions', {}) == delivery_deps
                                and (target not in delivery_revisions or
                                     execution.get('target_revision') == delivery_revisions[target]))
        needed_dependencies = delivery_deps if executed_on_delivery else {name: dependencies.get(name) for name in relevant}
        missing_dependencies = any(revision is None for revision in needed_dependencies.values())
        if (target and row is None) or missing_dependencies:
            status, reason = 'UNKNOWN', '先核对该交付线或其依赖的候选版本'
        elif (set(relevant) | {target}) & conflicts:
            status, reason = 'UNKNOWN', '候选或依赖的提交树证据冲突，先核实原报告适用范围'
        else:
            status, reason = reuse_execution(criterion, observation, row, output, needed_dependencies, rules)
        if affected_delivery and (not executed_on_delivery or status != 'reusable'):
            add('delivery_case:' + key, 'pending', ('delivery',), '合并树不同或未知，缺实际交付版本的用例证据')
        evidence = dict(observation, execution={name: value for name, value in execution.items()
                        if name != 'observed_at'}) if observation else None
        item_digest = quality.digest([scope_digest, criterion, expected_revision(criterion, row, output),
                                      needed_dependencies, evidence])
        if status == 'reusable':
            confirmation_inputs[key] = item_digest
        add('case:' + key, status, reason=reason, raw_result=execution.get('raw_result'),
            source_ref=execution.get('source_ref'), digest=item_digest)
    if set(observations) - set(criteria):
        raise ValueError('报告引用了当前范围未声明的验收项')
    targets = {None} if independent else ids
    for target in sorted(targets, key=str):
        for group in sorted(expected - {'artifact'}):
            if (target, group) not in coverage:
                add('coverage:%s:%s' % (target, group), 'pending', reason='缺少项目规定的验收场景')
    if kind == 'artifact' and (None, 'artifact') not in coverage:
        add('coverage:artifact', 'pending', reason='缺少实际加载产物后的可观察断言')

    if contract.get('jira_approvals'):
        from workflow import jira_collect
        _, jira_spec = jira_collect.config(base, routing)
        for name, approval in contract['jira_approvals'].items():
            field = jira_spec['fields'][name]['jira_id']
            observed, value = jira_collect.field_value(snapshot['issue']['fields'], field)
            if not observed or not isinstance(value, dict) or not value.get('id') or value.get('value') not in approval['values']:
                add('jira:' + name, 'pending', approval['actions'], '缺少 Jira 原审批人的项目确认')
    def acceptance_fingerprint():
        return quality.digest([scope_digest, {k: candidate_identity(v) for k, v in stations.items()},
                               delivery_revisions, output.get('digest'), confirmation_inputs, document.get('verification')])

    def sufficient_it():
        return (status_rules.get('allow_accepted_it_without_test') is True and bool(stations) and bool(owner)
                and proof(document.get('acceptance_confirmation'), acceptance_fingerprint(), actor=owner)
                and all(accepted_it(rules, key, structured.get(key), criteria, confirmation_inputs)
                        for key in stations))

    linked_problems, tests, _ = jira_tests.linked_tests(snapshot, issue, rules, sufficient_it=sufficient_it)
    for test in tests:
        if test.get('status_rule'):
            confirmation_inputs['jira:' + test['key']] = quality.digest(jira_tests.status_assessment(test))
    acceptance_digest = acceptance_fingerprint()
    if not owner or not proof(document.get('acceptance_confirmation'), acceptance_digest, actor=owner):
        add('acceptance_confirmation', 'pending', reason='经办人需确认当前候选及可采用证据', digest=acceptance_digest)
    if independent or stations:
        for key, material in structured.items():
            problems = manual_coverage(rules, material, key, criteria, observations, confirmation_inputs,
                                       document.get('test_confirmations') or {}, owner, tests)
            if problems:
                add(key + ':manual_coverage', 'pending', reason='；'.join(problems))
        for index, reason in enumerate(linked_problems):
            add('linked_tests:%s' % index, 'pending', reason=reason)
        for test in tests:
            key = test['key']
            if test.get('status_rule'):
                assessment = jira_tests.status_assessment(test)
                if not assessment['passed']:
                    add('test:' + key, 'pending', reason='；'.join(assessment['problems']))
                continue
            matching = [cid for cid, criterion in criteria.items() if criterion['case_ref'] == key
                        and criterion['case_version'] == test['case_version'] and criterion['method'] == test['method']
                        and criterion['kind'] != 'reproduction']
            if not matching or any(cid not in confirmation_inputs or not proof(
                    (document.get('test_confirmations') or {}).get(cid), confirmation_inputs[cid], actor=owner)
                    for cid in matching):
                add('test:' + key, 'pending', reason='关联 Test 缺少当前用例证据或逐项人工确认')
    if not independent:
        requirement = jira_status.test_link_requirement(status_rules, snapshot['issue']['fields'])
        for reason in jira_status.test_link_transition_problems(requirement):
            add('jira:tests_passed:linked_test', 'pending', ('tests_passed',), reason)
        for index, reason in enumerate(jira_status.tests_passed_form_problems(status_rules, snapshot)):
            add('jira:tests_passed:field:%s' % index, 'pending', ('tests_passed',), reason)

    return {'issue_key': issue, 'issue_id': routing['issue_id'], 'task_class': routing['task_class'], 'mode': 'external',
            'scope_digest': scope_digest, 'acceptance_digest': acceptance_digest,
            'repositories': {key: candidate_identity(row) for key, row in stations.items()},
            'checks': checks, 'actions': {action: ({'applicable': False, 'blocking': []}
                if ((independent and action in ('pr_ready', 'tests_passed'))
                    or (action == 'pr_ready' and permitted and declared_valid and not open_targets)) else
                {'applicable': True, 'blocking': [row['id'] for row in checks
                    if action in row['applies_to'] and row['status'] != 'reusable']})
                for action in QUALITY_ACTIONS},
            'jira_backfill': 'independent', 'source_ref': routing['source_ref'],
            'handoff': handoff_context(rules, snapshot)}


def managed(base, task, snapshot=None):
    """Project the original run without recording new execution or approval events."""
    from workflow import jira_status, pr_ready, repair_delivery, station
    rules = quality.config(base, task)
    if not quality.enabled(task, rules):
        raise ValueError('当前任务未启用质量检查')
    if snapshot is not None:
        profile = project_rules.load_profile(station=base)
        routing = issue_routing.resolve(profile, task['issue_key'], snapshot)
        bound = issue_routing.check_task(profile, task, snapshot['issue']['fields'])
        if bound and bound['issue_id'] != routing['issue_id']:
            raise ValueError('Jira 验收快照的工作项 ID 与当前 run 不符')
    ctx = jira_tests.with_snapshot(quality.context(base, task), snapshot, rules)
    report = quality.report(quality.load(base, task), rules, ctx, base=base, task=task)
    point = report['checkpoints'][jira_tests.acceptance_checkpoint(rules)]
    pending = list(point['problems'])
    if not point['reviewed'] or point['outcome'] != 'accept':
        pending.append('当前验收检查点尚未确认接受')
    completion = station.evaluate_completion(base, task)
    delivery = completion['problems']
    if completion['ready']:
        delivery = repair_delivery.close_problems(base, task, completion['proof'])
    actions = {'acceptance': {'blocking': pending}, 'delivery': {'blocking': delivery}}
    if snapshot is not None:
        tests_ok, _, reasons, _ = jira_status.tests_passed_ready(base, task, snapshot)
        actions['tests_passed'] = {'blocking': [] if tests_ok else reasons}
        ready = pr_ready.check_snapshot(base, task['issue_key'], snapshot)
        actions['pr_ready'] = {'blocking': [problem for check in ready['checks'].values() for problem in check['problems']]}
    return {'issue_key': task['issue_key'], 'run_id': task['run_id'], 'task_class': task['task_class'], 'mode': 'managed',
            'actions': actions, 'checkpoints': report['checkpoints'], 'items': report['items'], 'jira_backfill': 'independent',
            'handoff': handoff_context(rules, snapshot, task)}

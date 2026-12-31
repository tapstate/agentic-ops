"""Prepare a Jira delivery transition from already merged PRs."""
from urllib.parse import urlsplit

from workflow import acceptance_checklist, issue_versions, jira_collect, jira_status, jira_watermark, project_rules, quality, repair_delivery, task_store


def next_transition(rules, status, snapshot):
    for trigger in ('merged', 'pr_submitted', 'tests_passed', 'takeover'):
        rule = rules.get('attempts', {}).get(trigger, {})
        if jira_status.status_matches(rule, status, 'from'):
            return trigger, rule, jira_status.transition_for(snapshot, rule)
    return None, {}, None


def field_is_complete(row):
    value = row['current_jira_value']
    if not row['current_jira_observed'] or not jira_collect.present(value):
        return False
    if isinstance(value, str) and not value.strip():
        return False
    if isinstance(value, dict) and value.get('type') == 'doc':
        return row['schema'].get('type') == 'string' and has_document_content(value)
    if row['schema'].get('type') in ('priority', 'issuetype', 'resolution', 'version'):
        return isinstance(value, dict) and acceptance_checklist.text(value.get('id'))
    return not row['schema'].get('type') or row['valid_value']


def has_document_content(node):
    if not isinstance(node, dict):
        return False
    content = node.get('content')
    return (node.get('type') in ('inlineCard', 'blockCard', 'media') or
            acceptance_checklist.text(node.get('text')) or
            isinstance(content, list) and any(has_document_content(child) for child in content))


def needed_fields(base, task, snapshot, transition, rule, deliveries, profile, status_rules):
    fields = snapshot['issue']['fields']
    packet = jira_collect.collect(base, task, 'transition', jira_status.transition_snapshot(snapshot, transition))
    required = set(jira_status.scoped_decision_fields(packet, transition, rule, status_rules))
    screen = (transition or {}).get('fields') or {}
    needed = set()
    versions = issue_versions.rules(base, task)
    development_only = (versions and deliveries and
                        all(row['base_branch'] == versions['preferred_branch'] for row in deliveries))
    native = jira_status.missing_fields(fields, transition or {}, rule.get('native_required_fields'))
    for field, row in packet['fields'].items():
        # editmeta describes ordinary edits. Only the mapped project fields and
        # the active transition screen can require a value for this transition.
        if not row['required'] or not (row['logical_keys'] or field in required):
            continue
        if (field == 'fixVersions' and development_only and field not in (rule.get('native_required_fields') or {})
                and not (isinstance(screen.get(field), dict) and screen[field].get('required'))):
            continue
        if not field_is_complete(row):
            needed.add(field)
    if deliveries:
        primary = acceptance_checklist.primary_repositories(profile, status_rules)
        pr_urls = {urlsplit(row['url']).path for row in deliveries if row['url'] and row['repository'] in primary}
        for field, row in packet['fields'].items():
            if 'original_pr_url' in row['logical_keys'] and row['required'] and field not in needed:
                value = row['current_jira_value']
                url = urlsplit(value if isinstance(value, str) else '')
                if url.scheme != 'https' or url.netloc.lower() != 'github.com' or url.path.rstrip('/') not in pr_urls:
                    needed.add(field)
    if versions and not jira_collect.present(fields.get(versions['field'])):
        needed.add(versions['field'])
    for item in native:
        needed.add(item['field'])
    for unknown in packet['unknown']:
        field = unknown.get('field')
        if unknown.get('due') and (not field or field in required or field in needed):
            needed.add(field or 'transition_form')
    return needed


def delivery_version_problems(base, task, snapshot, acceptance, deliveries, required_targets):
    spec = issue_versions.rules(base, task)
    if not spec:
        return [], []
    # Reuse the same release-line rule as managed delivery. The confirmed scope
    # ties native Jira version IDs to actual target branches.
    branches = {row['base_branch'] for row in deliveries
                if row['repository'] == spec['product_repository'] or row['target'] in required_targets}
    branches.discard(spec['preferred_branch'])
    if not branches:
        return [], []
    versions = (acceptance.get('scope') or {}).get('delivery_versions') or {}
    problems, expected = [], set()
    for branch in sorted(branches):
        row = versions.get(branch) if isinstance(versions, dict) else None
        try:
            recorded = repair_delivery.ids(row['fix_version_ids']) if isinstance(row, dict) else set()
        except (KeyError, ValueError):
            recorded = set()
        if not recorded or not acceptance_checklist.text(row.get('source_ref')):
            problems.append('待确认已合并修复线对应的 Jira Fix Version：' + branch)
        expected.update(recorded)
    try:
        actual = repair_delivery.field_ids(snapshot['issue'], task, 'fixVersions')
    except ValueError:
        actual = set()
    return problems, ['fixVersions'] if expected - actual else []


def valid_release_basis(rows, preferred_branch):
    if not isinstance(rows, list) or not rows:
        return False
    for row in rows:
        if not isinstance(row, dict) or not acceptance_checklist.text(row.get('source_ref')):
            return False
        if row.get('kind') == 'release_inventory':
            continue
        ref = row.get('ref')
        if (row.get('kind') != 'release_ref' or not acceptance_checklist.text(ref)
                or ref == preferred_branch or ref.endswith('/' + preferred_branch)
                or not acceptance_checklist.commit(row.get('revision'))):
            return False
    return True


def release_impact(base, task, identity, snapshot, deliveries, assessment):
    spec = issue_versions.rules(base, task)
    if not spec:
        return None
    if not isinstance(assessment, dict):
        return {'status': 'missing', 'digest': None, 'missing_fields': [],
                'blockers': ['缺少发布线影响分析：核对在用发行版本、源码和既有回补决定']}

    fields = snapshot['issue']['fields']
    actor = (fields.get('assignee') or {}).get('accountId')
    blockers, missing_fields = [], []
    coverage, source_ref = assessment.get('coverage'), assessment.get('source_ref')
    disposition = assessment.get('disposition')
    unresolved, targets = assessment.get('unresolved'), assessment.get('required_targets')
    if (not all(acceptance_checklist.text(value) for value in (coverage, source_ref, disposition))
            or any(not isinstance(rows, list) or not all(acceptance_checklist.text(row) for row in rows)
                   or len(rows) != len(set(rows)) for rows in (unresolved, targets))):
        return {'status': 'pending', 'digest': None, 'missing_fields': [],
                'blockers': ['发布线影响分析需说明已核对范围、依据、回补处置、待确认事项和必修交付项']}
    basis = assessment.get('basis')
    if not valid_release_basis(basis, spec['preferred_branch']):
        return {'status': 'pending', 'digest': None, 'missing_fields': [],
                'blockers': ['缺少可核验的发布范围依据：提供发行线 Git ref 和完整 SHA，或直接的发行清单依据']}
    try:
        affected = repair_delivery.ids(assessment.get('affected_version_ids'))
    except ValueError as error:
        return {'status': 'pending', 'digest': None, 'missing_fields': [], 'blockers': [str(error)]}

    try:
        observed = repair_delivery.field_ids(snapshot['issue'], task, spec['field'])
    except ValueError as error:
        observed = set()
        blockers.append(str(error))
        missing_fields.append(spec['field'])
    if affected - observed:
        missing_fields = [spec['field']]
    if observed - affected:
        blockers.append('Jira 仍有影响版本未纳入本次分析：' + '、'.join(sorted(observed - affected)))
    if unresolved:
        blockers.append('发布线影响尚待确认：' + '；'.join(unresolved))
    decision = assessment.get('decision')
    if decision != ('backport' if targets else 'no_backport'):
        blockers.append('待明确是否回补，并核对决定与必修交付项一致')
    covered = {row['target'] for row in deliveries if row['base_branch'] != spec['preferred_branch']}
    for target in sorted(set(targets) - covered):
        blockers.append('必修发布交付尚未核实合并：' + target)

    details = {'coverage': coverage, 'source_ref': source_ref, 'decision': decision, 'disposition': disposition,
               'basis': sorted(basis, key=quality.digest), 'affected_version_ids': sorted(affected),
               'required_targets': sorted(targets), 'unresolved': sorted(unresolved)}
    delivered = [{field: row[field] for field in ('target', 'repository', 'base_branch', 'number', 'head_sha', 'merge_sha')}
                 for row in deliveries]
    digest = quality.digest([identity, spec, delivered, details])
    confirmation = assessment.get('confirmation')
    if not actor or not acceptance_checklist.proof(confirmation, digest, actor=actor):
        blockers.append('待研发核实发布线影响范围及回补处置')
    return {'status': 'pending' if blockers or missing_fields else 'confirmed', 'digest': digest,
            'blockers': blockers, 'missing_fields': missing_fields, **details}


def active_scope_problems(base, current, deliveries):
    if current is None or not current.get('engineering_baseline'):
        return []
    from workflow import station_source
    baseline = current['engineering_baseline']
    try:
        source = station_source.inspect(base, baseline)
    except (OSError, ValueError) as error:
        return ['当前工位源码核验失败：' + str(error)]
    withdrawn = task_store.withdrawn_repositories(current)
    actual = {(r['repository'], r['base_branch'], r['work_branch'], r['head_sha']) for r in deliveries}
    problems = []
    if repair_delivery.enabled(current):
        from workflow import external_sync
        latest_line = external_sync.load(base, current).get('repair_line', {})
        next_branch = latest_line.get('next_branch')
        if next_branch and not any(row['base_branch'] == next_branch for row in deliveries):
            problems.append(repair_delivery.next_line_guidance(next_branch))
    for name, binding in current['task_repositories'].items():
        state = source.get(name, {})
        if (name, binding['target_branch'], binding['work_branch'], state.get('head')) not in actual:
            problems.append('交付清单未核对此工位的当前候选：' + name)
    for name, state in source.items():
        if state.get('dirty'):
            problems.append('工位仍有未保全的源码修改：' + name)
        elif name in withdrawn and station_source.withdrawn_checkout_matches(state, baseline['repositories'][name], withdrawn[name]):
            continue
        elif name not in current['task_repositories'] and state.get('head') != baseline['repositories'][name]['commit_sha']:
            problems.append('工位有未纳入交付范围的候选：' + name)
    return problems


def external_delivery(base, issue, acceptance, profile):
    report = acceptance_checklist.external(base, issue, acceptance)
    candidates = acceptance_checklist.candidates(acceptance, profile)
    deliveries = []
    problems = list(report['actions']['delivery']['blocking'])
    for key, row in candidates.items():
        merged = acceptance_checklist.merge_revision(row)
        pr = row.get('pr') or {}
        if not merged or acceptance_checklist.handoff_timestamp(pr.get('merged_at')) is None:
            problems.append(key + ':merged_readback')
        else:
            deliveries.append(dict(acceptance_checklist.candidate_identity(row), target=key,
                                   number=pr['number'], url=pr['url'], merged_at=pr['merged_at'], merge_sha=merged))
    if not candidates:
        problems.append('缺少任务所需的 PR 交付清单')
    return report, sorted(deliveries, key=lambda row: row['target']), problems


def plan(base, issue, document, current=None):
    from workflow import jira_backfill
    snapshot = document['snapshot']
    profile, identity, binding = jira_backfill.snapshot_identity(base, issue, snapshot)
    task = dict(binding, run_id=None, facts={'jira_routing': binding}, issue_key=issue)
    fields = snapshot['issue']['fields']
    status = fields['status']['name']
    rules = jira_status.config(base, task)
    merge_rule = rules.get('attempts', {}).get('merged')
    if not merge_rule or not merge_rule.get('require_delivery') or merge_rule.get('external_settlement') is not True:
        raise ValueError('当前项目及 Jira 类型没有已配置的 Merged 交付转换')
    materials = document.get('acceptance', {})
    if not isinstance(materials, dict):
        raise ValueError('acceptance 必须为已有成果的验收材料对象')
    acceptance = dict(materials, jira=snapshot)
    complete = current is not None and current.get('outcome') == 'completed'
    already_merged = jira_status.status_matches(merge_rule, status, 'to')
    settled = (jira_backfill.verified_merge_for_run(base, current)
               if complete and already_merged and not materials else None)
    if settled:
        report = {'mode': 'managed', 'scope_digest': None, 'acceptance_digest': None,
                  'handoff': acceptance_checklist.handoff_context(quality.config(base, current), snapshot, current),
                  'checks': [], 'jira_backfill': 'independent',
                  'actions': {action: {'applicable': False, 'blocking': []}
                              for action in acceptance_checklist.QUALITY_ACTIONS}}
        deliveries, problems = settled['deliveries'], []
        if repair_delivery.enabled(current):
            problems.extend(repair_delivery.close_problems(base, current, current['terminal_proof'], snapshot['issue']))
    else:
        report, deliveries, problems = external_delivery(base, issue, acceptance, profile)
    active = current if not complete else None
    problems.extend(active_scope_problems(base, active, deliveries))

    trigger, rule, transition = next_transition(rules, status, snapshot)
    if transition is not None and not isinstance(transition.get('fields'), dict):
        transition = None
    if not already_merged and transition is None:
        problems.append('当前 Jira 状态缺少项目已映射的可用转换及实时表单')
    if trigger == 'tests_passed':
        problems.extend(report['actions']['tests_passed']['blocking'])
    else:
        problems.extend(jira_status.test_link_transition_problems(jira_status.test_link_requirement(rules, fields)))
    local_completion = None
    if current is not None and (trigger == 'merged' or already_merged):
        if complete:
            local_completion = {'status': 'completed', 'blocking': [], 'next_action': None}
            if not already_merged:
                problems.append('原 run 已完成；先核对 Jira 现状及原完成回执')
        else:
            local_ready, local_blockers = jira_status.delivery_ready(base, current, 'merged', snapshot)
            next_action = 'resolve_delivery_blockers'
            if local_ready:
                next_action = 'advance_completed' if already_merged else 'sync_jira_then_complete'
            local_completion = {'status': 'ready' if local_ready else 'blocked', 'blocking': local_blockers,
                                'next_action': next_action}
            problems.extend(local_blockers)
        local_completion.update(run_id=current['run_id'], stage=current['stage'])
        report['handoff']['local_run'] = {'run_id': current['run_id'], 'stage': current['stage'],
                                          'takeover_version': current.get('facts', {}).get('agenticops_version')}
    missing = needed_fields(base, task, snapshot, transition, rule, deliveries, profile, rules)
    release = release_impact(base, task, identity, snapshot, deliveries, document.get('release_impact'))
    settling = trigger == 'merged' or (already_merged and active is not None)
    if not settled:
        required_targets = (release or {}).get('required_targets', []) if settling else []
        version_blockers, version_missing = delivery_version_problems(
            base, task, snapshot, acceptance, deliveries, required_targets)
        problems.extend(version_blockers)
        missing.update(version_missing)
    if release and settling:
        problems.extend(release['blockers'])
        missing.update(release['missing_fields'])
    missing = sorted(missing)
    field_guidance = jira_status.guidance_for(missing, rules, task)
    for entry in field_guidance:
        observed, _ = jira_collect.field_value(fields, entry['field'])
        entry['state'] = 'needs_value_or_correction' if observed else 'unread'
    actor = snapshot.get('current_user', {}).get('accountId')
    if not acceptance_checklist.text(actor) or actor != (fields.get('assignee') or {}).get('accountId'):
        problems.append('需要同一 Jira 连接的当前经办人')
    if local_completion is not None and not complete and (problems or missing):
        local_completion.update(status='blocked', next_action='resolve_delivery_blockers',
                                blocking=list(dict.fromkeys([*problems, *('待补齐 Jira 字段：' + field for field in missing)])))
    updated = fields.get('updated')
    acceptance_checklist.instant(updated)
    markers = {key: {k: v for k, v in row.items() if k != 'source_ref'} for key, row in
               jira_watermark.field_observations(snapshot, profile['jira']['takeover_watermark']).items()}
    target_statuses = sorted({rule['to'], *rule.get('to_aliases', [])}) if rule else []
    conditions = {'before_status': fields['status'], 'jira_updated': updated, 'ownership_fields': markers,
                  'handoff': snapshot.get('previous_takeover'), 'target_statuses': target_statuses,
                  'target_status_id': str((transition or {}).get('to', {}).get('id') or '')}
    ready = not (already_merged or problems or missing)
    request = {**identity, 'transition': {'id': str(transition['id'])}} if ready else None
    context = {'request': request, 'conditions': conditions, 'actor': actor, 'transition_trigger': trigger,
               'deliveries': deliveries, 'acceptance_digest': report['acceptance_digest'],
               'scope_digest': report['scope_digest']}
    if release is not None:
        context['release_impact'] = release
    if local_completion is not None:
        context['local_completion'] = local_completion
    jira_collect.require_safe(project_rules.load_admission(station=base), context, 'Jira 已合并成果收尾')
    return {**context, 'digest': quality.digest(context), 'status': 'already_merged' if already_merged else
            'ready' if ready else 'blocked', 'blockers': list(dict.fromkeys(problems)), 'missing_fields': missing,
            'field_guidance': field_guidance,
            'acceptance': report}


def readback(record, snapshot, result):
    fields = snapshot['issue']['fields']
    observed = acceptance_checklist.instant(fields.get('updated'))
    conditions = record['conditions']
    before = acceptance_checklist.instant(conditions['jira_updated'])
    status = fields.get('status') or {}
    if result == 'not_written':
        return observed >= before and status == conditions['before_status']
    return (observed > before and status.get('name') in conditions['target_statuses'] and
            (not conditions['target_status_id'] or str(status.get('id')) == conditions['target_status_id']))

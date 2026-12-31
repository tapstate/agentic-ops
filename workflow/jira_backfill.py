"""Prepare and read back authorized Jira fact edits without establishing a task run."""
import copy
import json
import re
from pathlib import Path

from workflow import execution, issue_routing, jira_collect, jira_ownership, jira_watermark, project_rules, quality, quality_write, task_store
from workflow.acceptance_checklist import instant, proof, text


COMPATIBILITY_CONTRACT = "contracts/jira-backfill-state-v1.json"
MERGED_CONTRACT = "contracts/jira-external-merged-v1.json"
ASSISTANCE_CONTRACT = "contracts/jira-backfill-assistance-v1.json"


def state_path(base):
    return task_store.state_path(base) / 'jira-backfill.json'


def record_digest(row):
    return quality.digest({k: v for k, v in row.items()
                           if k not in ('record_digest', 'status', 'readback_ref', 'release_control_digest')})


def valid_operation(row):
    # 旧版只认识 backfill / merged。说明未结时不能让旧入口按字段结果提前结清。
    kind = row.get('kind', 'backfill')
    if 'assistance' not in row:
        return kind in ('backfill', 'merged')
    note = row['assistance']
    if (not isinstance(note, dict) or type(note.get('schema_version')) is not int or note['schema_version'] != 1
            or not all(text(note.get(k)) for k in ('body', 'operation_id', 'author_account_id'))
            or note.get('delivery_marker') != 'AgenticOps operation ' + note['operation_id']
            or note.get('body_transport') != 'literal-html-v1'
            or any(note.get(k) != row['request'].get(k) for k in ('site', 'issue_key'))):
        return False
    if row['status'] == 'intent':
        return kind == 'assisted_backfill' and (
            note.get('status') == 'waiting_fields' and not note.get('field_readback_ref') or
            note.get('status') in ('ready', 'intent', 'created') and text(note.get('field_readback_ref'))
            and (note['status'] != 'created' or text(note.get('comment_id'))))
    return (kind == 'backfill' and text(note.get('source_ref')) and
            (row['status'] == 'verified' and note.get('status') in ('verified', 'not_written')
             and note.get('field_readback_ref') == row.get('readback_ref') or
             row['status'] == 'not_written' and note.get('status') == 'not_required'))


def load(base):
    path = state_path(base)
    if path.is_symlink() or path.exists() and not path.is_file():
        raise ValueError('Jira 补录回执不是受管普通文件')
    if not path.exists():
        return {'schema_version': 1, 'operations': {}}
    state = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(state, dict) or state.get('schema_version') != 1 or not isinstance(state.get('operations'), dict)
            or any(not isinstance(row, dict) or row.get('status') not in ('intent', 'verified', 'not_written') or row.get('operation_id') != key
                   or not valid_operation(row)
                   or row.get('request_digest') != quality.digest(row.get('request'))
                   or row.get('record_digest') != record_digest(row)
                   for key, row in state['operations'].items())):
        raise ValueError('Jira 补录回执损坏；保留原记录核对')
    return state


def operation_status(row):
    result = {'operation_id': row['operation_id'], 'status': row['status']}
    if row.get('readback_ref'):
        result['readback_ref'] = row['readback_ref']
    if row['status'] == 'intent':
        result['next_step'] = 'merged-readback' if row.get('kind') == 'merged' else 'backfill-readback'
    note = row.get('assistance')
    if note:
        result.update(plan_digest=row['plan_digest'], field_status='verified' if note.get('field_readback_ref') else row['status'],
                      field_readback_ref=note.get('field_readback_ref'), field_write_ref=note.get('field_write_ref'),
                      assistance_status=note['status'],
                      comment_operation_id=note['operation_id'],
                      delivery_marker=note['delivery_marker'], comment_id=note.get('comment_id'),
                      author_account_id=note['author_account_id'], comment_ref=note.get('source_ref'))
        if note['status'] == 'ready':
            result['next_step'] = 'backfill-comment-prepare'
        elif note['status'] in ('intent', 'created'):
            result['next_step'] = 'backfill-comment-readback'
        elif note['status'] == 'not_written':
            result['status'] = 'partial'
            result['warning'] = '字段已核实，协助说明未写入，不可据此认定参与记录完整'
    return result


def operation_kind(record):
    return 'merged' if record.get('kind') == 'merged' else 'backfill'


def require_no_pending(base):
    for row in load(base)['operations'].values():
        if row['status'] == 'intent':
            raise ValueError('Jira 写入 %s 结果待核实；先执行 %s' % (row['operation_id'], operation_status(row)['next_step']))


def verified_merge_for_run(base, task):
    """Find a verified Merged receipt bound to this run's Jira and delivery facts."""
    operations = [row for row in load(base)['operations'].values()
                  if row.get('transition_trigger') == 'merged' and row['status'] == 'verified']
    routing = task.get('facts', {}).get('jira_routing') or {}
    if not operations or not routing.get('issue_id') or not routing.get('issue_type_id'):
        return None
    from workflow import station_context
    site = project_rules.load_profile(station=base)['jira']['site'].rstrip('/')
    mapping = jira_watermark.config(base)['marker_fields']
    station = station_context.read_binding(base)['station_id']
    current = {(r['repository'], str(r['pr']), r['pr_head'], r['merge_commit'])
               for binding in task.get('task_repositories', {}).values()
               for r in binding.get('deliveries', []) if not r.get('superseded_by')}
    if not current:
        return None
    for row in reversed(operations):
        request = row['request']
        markers = row['conditions']['ownership_fields']
        if (request['site'] != site or request['issue_key'] != task['issue_key'] or request['issue_id'] != routing['issue_id']
                or request['issue_type_id'] != routing['issue_type_id']
                or markers.get(mapping['run_id'], {}).get('value') != task['run_id']
                or markers.get(mapping['station'], {}).get('value') != station):
            continue
        observed = {(r['repository'], str(r['number']), r['head_sha'], r['merge_sha']) for r in row['deliveries']}
        if current <= observed:
            return row
    return None


def rollback_problem(base, *, merged_only=False, assistance_only=False):
    operations = load(base)['operations']
    if assistance_only:
        pending = [key for key, row in operations.items() if row.get('kind') == 'assisted_backfill']
        return ('先核实原补录字段和协助说明：' + '、'.join(pending)) if pending else None
    if merged_only:
        operations = {key: row for key, row in operations.items() if row.get('kind') == 'merged'}
        if not operations:
            return None
    pending = [key for key, row in operations.items() if row['status'] == 'intent']
    if pending:
        return '未结 Jira 补录先按原操作回读：' + '、'.join(pending)
    if state_path(base).exists():
        return '当前工位有 Jira 补录回执；用支持该回执的版本清理后再切换'
    return None


def clear(base):
    """Only the station lifecycle may discard settled receipts under its lock."""
    require_no_pending(base)
    state_path(base).unlink(missing_ok=True)


def append_facts(current, entries):
    """Use unmodified ADF nodes and add plain paragraphs with traceable sources."""
    if current is None:
        current = {'version': 1, 'type': 'doc', 'content': []}
    if (not isinstance(current, dict) or current.get('version') != 1 or current.get('type') != 'doc'
            or not isinstance(current.get('content'), list) or set(current) != {'version', 'type', 'content'}):
        raise ValueError('现有字段需 REST v3 原生 ADF 回读，避免覆盖人工富文本')
    output = copy.deepcopy(current)
    added = []
    for entry in entries:
        content = entry['text'] + '\n来源 ' + entry['source_ref']
        addition = [{'type': 'paragraph', 'content': [{'type': 'text', 'text': line}]}
                    for line in content.splitlines() if line.strip()]
        original = output['content']
        if not any(original[i:i + len(addition)] == addition for i in range(len(original))):
            original.extend(addition)
            added.append(entry['source_ref'])
    return output, added


def contains_edit(expected, observed, schema, field):
    if jira_collect.field_matches(expected, observed, schema, field):
        return True
    if (not isinstance(expected, dict) or not isinstance(observed, dict) or set(observed) != set(expected)
            or not isinstance(observed.get('content'), list) or not isinstance(expected.get('content'), list)):
        return False
    # A later append can retain the full original document and all facts of this operation.
    prefix = observed['content'][:len(expected['content'])]
    return dict(observed, content=prefix) == expected


def snapshot_identity(base, issue, snapshot):
    profile = project_rules.load_profile(station=base)
    binding = issue_routing.resolve(profile, issue, snapshot)
    return profile, {'site': profile['jira']['site'].rstrip('/'), 'issue_id': binding['issue_id'],
                     'issue_key': issue, 'issue_type_id': binding['issue_type_id']}, binding


def observed_value(fields, key):
    """与接管字段一样核对所有原生值、映射值，保留 ADF、选项及明确的 null。"""
    if not key:
        return False, None
    mapped = fields.get('customFields', {})
    entries = mapped.values() if isinstance(mapped, dict) else mapped if isinstance(mapped, list) else []
    candidates = [fields[key]] if key in fields else []
    candidates.extend(row for row in entries if isinstance(row, dict) and row.get('id') == key)
    known = []
    for value in candidates:
        if isinstance(value, dict) and value.get('id') == key:
            if 'value' not in value:
                continue
            value = value['value']
        if known and known[0] != value:
            raise ValueError('Jira 字段原生值与映射值冲突：' + key)
        known.append(value)
    return (True, known[0]) if known else (False, None)


def structured_value_edits(spec, configuration, binding, snapshot, values, unavailable):
    allowed = configuration.get('external_backfill_values', {}).get(binding['task_class'], [])
    if not isinstance(values, dict) or set(values) - set(allowed):
        raise ValueError('结构化补录只能填写项目允许的缺失字段')
    edits = {}
    metadata = snapshot.get('field_metadata') or {}
    fields = snapshot['issue']['fields']
    for name, entry in sorted(values.items()):
        if (not isinstance(entry, dict) or set(entry) != {'value', 'source_ref'} or not text(entry['source_ref'])):
            raise ValueError('结构化补录值需要可核实的来源')
        spec_field = spec['fields'].get(name)
        if not spec_field:
            unavailable[name] = '项目未提供该补录字段的规格'
            continue
        matches = [key for key, row in metadata.items() if row.get('name') in spec_field.get('aliases', [])]
        key = spec_field.get('jira_id') or (matches[0] if len(matches) == 1 else None)
        meta = metadata.get(key, {})
        schema = meta.get('schema', {})
        try:
            observed, current = observed_value(fields, key)
        except ValueError as error:
            unavailable[name] = str(error)
            continue
        value = entry['value']
        if (not key or not observed or 'set' not in meta.get('operations', [])
                or not jira_collect.valid_value(value, schema, meta.get('allowedValues', []))):
            unavailable[name] = '缺少原生可编辑字段回读，或补充值与当前表单选项不符'
        elif jira_collect.field_matches(value, current, schema, key):
            continue
        elif jira_collect.present(current):
            unavailable[name] = '已有不同的字段值，请沿现有字段确认入口处理'
        else:
            edits[key] = (current, value, schema, name)
    return edits


def assistance_plan(base, option, request, actor, updated, changes, spec):
    if not isinstance(option, dict) or set(option) != {'participation_ref'} or not text(option['participation_ref']):
        raise ValueError('提供可公开的本次补录参与依据，或移除 assistance 仅预览字段')
    lines = ['AgenticOps 协助补录', '本次预览版本为%s。' % (quality.recording_version(base) or '未知'), '']
    for key, (name, sources) in sorted(changes.items()):
        aliases = spec['fields'].get(name, {}).get('aliases', [])
        label = next((alias for alias in aliases if alias != key), key)
        lines.append('补充了%s，依据为%s。' % (label, '、'.join(dict.fromkeys(sources))))
    lines.extend(['参与依据为%s。' % option['participation_ref'], '补录前 Jira 更新时间为%s。' % updated])
    body = '\n'.join(lines)
    operation_id = quality.digest([request, actor, updated, body])
    note = {'schema_version': 1, 'site': request['site'], 'issue_key': request['issue_key'],
            'body_transport': 'literal-html-v1', 'body': body, 'author_account_id': actor,
            'operation_id': operation_id, 'delivery_marker': 'AgenticOps operation ' + operation_id}
    quality_write.native_comment_request(note)  # 在授权前验证两种原生表示都能生成。
    return note


def plan(base, issue, document):
    snapshot = document['snapshot']
    profile, identity, binding = snapshot_identity(base, issue, snapshot)
    fields = snapshot['issue']['fields']
    actor = snapshot.get('current_user', {}).get('accountId')
    if not text(actor) or actor != (fields.get('assignee') or {}).get('accountId'):
        raise ValueError('独立补录需要同一 Jira 连接的当前经办人')
    task = task_store.read_task(base)
    if task and task['issue_key'] == issue and task.get('outcome') not in ('completed', 'interrupted'):
        bound = issue_routing.check_task(profile, task, fields)
        if bound:
            binding = bound
    configuration, spec = jira_collect.config(base, binding)
    mappings = configuration.get('external_backfill', {}).get(binding['task_class'])
    if not mappings:
        raise ValueError('项目未配置当前任务类型的独立事实字段')
    safe = project_rules.load_admission(station=base)
    proposals = document.get('facts', {})
    values = document.get('values', {})
    if not isinstance(proposals, dict) or not (proposals or values) or set(proposals) - mappings.keys():
        raise ValueError('只可补录项目配置的事实类别；审批、状态和受控版本需用原有入口')
    updated = fields.get('updated')
    instant(updated)
    before, after, material, unavailable = {}, {}, {}, {}
    changes = {}
    for logical, entries in sorted(proposals.items()):
        name = mappings[logical]
        key = (spec['fields'].get(name) or {}).get('jira_id', name)
        if (not isinstance(entries, list) or not entries or any(not isinstance(entry, dict)
                or set(entry) != {'text', 'source_ref'} or not all(text(v) for v in entry.values())
                for entry in entries)):
            raise ValueError('每项事实需要可核实内容与来源')
        field = (snapshot.get('field_metadata') or {}).get(key) or {}
        try:
            observed, current = observed_value(fields, key)
        except ValueError as error:
            unavailable[logical] = str(error)
            continue
        if (not observed or 'set' not in field.get('operations', [])
                or field.get('schema', {}).get('type') != 'string'
                or field.get('schema', {}).get('custom') != 'com.atlassian.jira.plugin.system.customfieldtypes:textarea'):
            unavailable[logical] = '缺少原生字段值或当前可编辑的 Jira 多行文本元数据'
            continue
        # The three factual sections can target the same Jira field.
        try:
            previous = after.get(key, current)
            updated_value, added = append_facts(previous, entries)
        except ValueError as error:
            unavailable[logical] = str(error)
            continue
        before[key] = current
        after[key] = updated_value
        if added:
            changes.setdefault(key, (name, []))[1].extend(added)
        material[key] = field['schema']
    for key in list(after):
        if before[key] == after[key]:
            del before[key], after[key], material[key]
    for key, (previous, result, schema, name) in structured_value_edits(spec, configuration, binding, snapshot, values, unavailable).items():
        before[key], after[key], material[key] = previous, result, schema
        changes[key] = (name, [values[name]['source_ref']])
    request = {**identity, 'fields': after}
    markers = {key: {k: v for k, v in row.items() if k != 'source_ref'} for key, row in
               jira_watermark.field_observations(snapshot, profile['jira']['takeover_watermark']).items()}
    conditions = {'before': before, 'jira_updated': updated, 'ownership_fields': markers,
                  'handoff': snapshot.get('previous_takeover')}
    context = {'request': request, 'conditions': conditions, 'field_schema': material,
               'actor': actor, 'facts': proposals, 'unavailable': unavailable}
    if values:
        context['values'] = values
    if 'assistance' in document and after:
        context['assistance'] = assistance_plan(base, document['assistance'], request, actor, updated, changes, spec)
    jira_collect.require_safe(safe, context, 'Jira 独立补录')
    return {**context, 'digest': quality.digest(context)}


def prior_write(stations, record):
    """分派锁内核实同票的字段及转换回执。换工位或换操作号不能复用旧快照。"""
    request, conditions = record['request'], record['conditions']
    kind = operation_kind(record)
    updated = instant(conditions['jira_updated'])
    for station in stations:
        for row in load(station)['operations'].values():
            previous = row['request']
            if previous['site'] != request['site'] or previous['issue_id'] != request['issue_id']:
                continue
            if row['operation_id'] == record['operation_id']:
                if operation_kind(row) != kind or row['plan_digest'] != record['plan_digest']:
                    raise ValueError('原补录操作号已绑定其它预览，请核对原工位：' + str(station))
                return row
            if row['status'] != 'verified':
                continue
            # 旧回执仅有写前时间。新回执还可拒绝写前至回读间的过期快照。
            verified = row.get('jira_updated') or row.get('assistance', {}).get('field_updated')
            stale = updated <= instant(row['conditions']['jira_updated'])
            if verified:
                observed = instant(verified)
                stale = updated < observed
                if updated == observed and operation_kind(row) == kind == 'backfill':
                    common = previous['fields'].keys() & request['fields'].keys()
                    stale = any(not contains_edit(previous['fields'][name], conditions['before'][name],
                                                  row['field_schema'][name], name) for name in common)
                if updated == observed and operation_kind(row) == kind == 'merged':
                    status = conditions['before_status']
                    target = row['conditions']['target_status_id']
                    stale = (status['name'] not in row['conditions']['target_statuses']
                             or bool(target and target != str(status.get('id'))))
            if stale:
                raise ValueError('同票已有写入回执，请刷新 Jira 原值并核对原操作：' + row['operation_id'])
    return None


def prepare(base, issue, document, *, kind='backfill'):
    key = document.get('operation_id')
    if not isinstance(key, str) or not re.fullmatch(r'op-[a-z0-9-]{8,80}', key):
        raise ValueError('补录需要稳定的 op- 操作编号')
    with task_store.task_state_lock(base, execution=False):
        from workflow import jira_status, station_operation
        state = load(base)
        if key in state['operations']:
            original = state['operations'][key]
            if (original['request']['issue_key'] != issue or original['plan_digest'] != document.get('plan_digest')
                    or operation_kind(original) != kind):
                raise ValueError('已有 Jira 写入编号绑定另一项操作')
            return {**operation_status(original), 'native_request': None}
        require_no_pending(base)
        task = task_store.read_task(base)
        if task and (task['issue_key'] != issue or jira_status.pending_field_writes(base, task)):
            raise ValueError('工位处理其它任务或原 Jira 字段写入未回读；先核实归属和原操作')
        operation = station_operation.read(base)
        if operation and operation['status'] != 'done':
            raise ValueError('工位仍有未结生命周期操作；先处理原操作')
        active = task if task and task.get('outcome') != 'completed' else None
        if kind == 'merged':
            from workflow import jira_merged
            current = jira_merged.plan(base, issue, document, task)
            if current['status'] != 'ready':
                return {**current, 'native_request': None}
        else:
            current = plan(base, issue, document)
        snapshot = document['snapshot']
        if active:
            task_store.require_development(base, active)
            jira_ownership.require(base, issue)
            marker = jira_watermark.status(base, active)
            if (current['request']['issue_id'] != marker['ownership']['issue_id']
                    or current['request']['issue_type_id'] != marker['issue_type_id']
                    or current['actor'] != marker['actor']['accountId']):
                raise ValueError('当前 Jira 任务、类型或登录用户与已核验的接管归属不符')
            observed = jira_watermark.marker_values(snapshot['issue']['fields'], jira_watermark.config(base), snapshot)
            if not jira_watermark.markers_equal(observed, marker['expected_fields'], marker['marker_fields']['begin_at']):
                raise ValueError('写前 Jira 四项标记与当前 run 不符，先核对归属')
            if any(row['outcome'] in ('ready', 'unknown', 'failed')
                   for row in jira_status.load_state(base, active)['attempts'].values()):
                raise ValueError('本任务有未确认的 Jira 状态转换；先回读原操作')
        ownership = jira_ownership.inspect(base, issue, snapshot, active)
        if kind == 'backfill' and not current['request']['fields']:
            return {'status': 'no_changes', 'native_request': None, 'unavailable': current['unavailable']}
        if (current['digest'] != document.get('plan_digest')
                or not proof(document.get('authorization'), current['digest'], actor=current['actor'])):
            raise ValueError('写前字段、修改时间、事实或授权已变化；刷新回读并确认本次 Jira 写入')
        check_ref = document['snapshot']['source_ref']
        control = execution.status(base)
        conditions = current['conditions']
        record = {'operation_id': key, 'plan_digest': current['digest'], 'request': current['request'],
                  'request_digest': quality.digest(current['request']), 'conditions': conditions,
                  'field_schema': current.get('field_schema', {}), 'execution_id': ownership['session_id'],
                  'release_on_finish': task is None and control['status'] == 'unclaimed',
                  'authorization': document['authorization']['proof'], 'source_ref': check_ref}
        if kind == 'merged':
            record.update(kind=kind, transition_trigger=current['transition_trigger'], deliveries=current['deliveries'])
        elif 'assistance' in current:
            record.update(kind='assisted_backfill', assistance=dict(
                current['assistance'], status='waiting_fields', run_id=task['run_id'] if task else None,
                authorization_digest=document['authorization']['digest']))
        jira_collect.require_safe(project_rules.load_admission(station=base), record, 'Jira 发送意图')
        record.update(record_digest=record_digest(record), status='intent')
        from workflow import project_selection
        with project_selection.dispatch(base, issue, current['request']['issue_id']) as stations:
            original = prior_write(stations, record)
            if original:
                return {**operation_status(original), 'native_request': None}
            identity = execution.enter(base, coordination=False)
            state['operations'][key] = record
            task_store._write_json_atomic(state_path(base), state)
            execution.touch(base, identity)
        return {**operation_status(record), 'native_request': record['request'],
                'conditions': conditions, 'unavailable': current.get('unavailable', {})}


def release_settled_claim(base, record):
    expected = record.get('release_control_digest')
    if not expected or task_store.read_task(base) is not None:
        return
    control = execution.status(base)
    if control['status'] == 'occupied' and control['control_digest'] == expected:
        try:
            session = execution.session_id()
        except ValueError:
            return  # Passive receipt lookup never claims an empty station.
        if control['session_id'] == session:
            execution.release(base, session)


def original_operation(base, issue, document, kind):
    execution.require_target(base, issue)
    state = load(base)
    record = state['operations'].get(document['operation_id'])
    if not record:
        raise ValueError('没有原 Jira 写入意图')
    if operation_kind(record) != kind:
        raise ValueError('回读入口与原 Jira 写入类型不符')
    _, identity, _ = snapshot_identity(base, issue, document['snapshot'])
    if any(record['request'][name] != value for name, value in identity.items()):
        raise ValueError('Jira 写入回读站点或任务身份不符')
    return state, record


def save_receipt(base, state, record):
    execution.enter(base, coordination=False)
    if record['status'] != 'intent':
        if record.get('kind') == 'assisted_backfill':
            record['kind'] = 'backfill'
        if record['release_on_finish']:
            record['release_control_digest'] = execution.status(base)['control_digest']
    record['record_digest'] = record_digest(record)
    task_store._write_json_atomic(state_path(base), state)
    release_settled_claim(base, record)
    return operation_status(record)


def fields_match(record, fields):
    for name, value in record['request']['fields'].items():
        present, current = observed_value(fields, name)
        if not present or not contains_edit(value, current, record['field_schema'][name], name):
            return False
    return True


def require_write_attribution(record, document):
    # 字段内容一致不能证明由本次协助写入。保留原调用回执或 Jira 变更记录依据。
    evidence = document['snapshot'].get('operation_result')
    if (document.get('result') not in (None, 'written') or not isinstance(evidence, dict)
            or evidence.get('operation_id') != record['operation_id'] or evidence.get('effect') != 'written'
            or evidence.get('author_account_id') != record['assistance']['author_account_id']
            or not text(evidence.get('source_ref'))):
        raise ValueError('本次补录归属未核实；请按原字段操作编号和写入账号核对原生回执或变更历史，禁止重发')
    return evidence['source_ref']


def readback(base, issue, document, *, kind='backfill'):
    with task_store.task_state_lock(base, execution=False):
        state, record = original_operation(base, issue, document, kind)
        key = document['operation_id']
        snapshot = document['snapshot']
        note = record.get('assistance')
        if record['status'] != 'intent' or note and note['status'] != 'waiting_fields':
            release_settled_claim(base, record)
            return operation_status(record)
        fields = snapshot['issue']['fields']
        source_ref = snapshot['source_ref']
        observed = instant(fields.get('updated'))
        before = instant(record['conditions']['jira_updated'])
        def not_written():
            rejection = snapshot.get('operation_result', {})
            return (isinstance(rejection, dict) and rejection.get('operation_id') == key and rejection.get('effect') == 'not_written'
                    and text(rejection.get('source_ref')))

        if kind == 'merged':
            from workflow import jira_merged
            result = document.get('result')
            if (result == 'not_written' and not not_written()) or not jira_merged.readback(record, snapshot, result):
                raise ValueError('Jira 转换结果未核实或状态不匹配；保留原操作，禁止盲目重发')
            new_status = 'not_written' if result == 'not_written' else 'verified'
        elif document.get('result') == 'not_written':
            if (not not_written() or observed < before
                    or any(observed_value(fields, name) != (True, value)
                           for name, value in record['conditions']['before'].items())):
                raise ValueError('需要原操作明确未写入依据及写前字段完整回读')
            new_status = 'not_written'
        else:
            if observed <= before or not fields_match(record, fields):
                raise ValueError('补录字段回读不完整、不匹配或未晚于写前；保留原操作，禁止盲目重发')
            new_status = 'verified'
        jira_collect.require_safe(project_rules.load_admission(station=base), source_ref, 'Jira 补录回读来源')
        if note and new_status == 'verified':
            write_ref = require_write_attribution(record, document)
            jira_collect.require_safe(project_rules.load_admission(station=base), write_ref, 'Jira 补录写入依据')
            note.update(status='ready', field_readback_ref=source_ref, field_updated=fields['updated'],
                        field_write_ref=write_ref)
        else:
            record.update(status=new_status, readback_ref=source_ref)
            if new_status == 'verified':
                record['jira_updated'] = fields['updated']
            if note:
                note.update(status='not_required', source_ref=source_ref)
        return save_receipt(base, state, record)


def prepare_comment(base, issue, document):
    """只签发原预览中的说明。已领取的载荷只能回读，不再派发。"""
    from workflow import jira_status, project_selection, station_operation
    with task_store.task_state_lock(base, execution=False):
        state, record = original_operation(base, issue, document, 'backfill')
        note = record.get('assistance')
        if not note or record['plan_digest'] != document.get('plan_digest'):
            raise ValueError('本批预览未授权发送该协助说明')
        if note['status'] != 'ready':
            return {**operation_status(record), 'native_request': None}
        snapshot = document['snapshot']
        if 'operation_result' in snapshot or document.get('result') not in (None, 'written'):
            require_write_attribution(record, document)
        fields = snapshot['issue']['fields']
        actor = note['author_account_id']
        if (actor != snapshot.get('current_user', {}).get('accountId')
                or actor != (fields.get('assignee') or {}).get('accountId')
                or not proof({'digest': note['authorization_digest'], 'proof': record['authorization']},
                             record['plan_digest'], actor=actor)):
            raise ValueError('协助说明的原授权、登录用户或经办人不符')
        task = task_store.read_task(base)
        if ((task['run_id'] if task else None) != note['run_id'] or task and task['issue_key'] != issue
                or (station_operation.read(base) or {}).get('status', 'done') != 'done'):
            raise ValueError('工位任务或运行已变化，保留原补录操作')
        active = task if task and task.get('outcome') != 'completed' else None
        if active:
            task_store.require_development(base, active)
            jira_ownership.require(base, issue)
            if (jira_status.pending_field_writes(base, active) or any(row['outcome'] in ('ready', 'unknown', 'failed')
                    for row in jira_status.load_state(base, active)['attempts'].values())):
                raise ValueError('先回读原 Jira 字段或状态写入')
        jira_ownership.inspect(base, issue, snapshot, active)
        rules = jira_watermark.config(base)
        actual = jira_watermark.marker_values(fields, rules, snapshot)
        expected = {k: v['value'] for k, v in record['conditions']['ownership_fields'].items()}
        if (not jira_watermark.markers_equal(actual, expected, rules['marker_fields']['begin_at'])
                or instant(fields.get('updated')) < instant(note['field_updated']) or not fields_match(record, fields)):
            raise ValueError('原补录字段或接管归属已变化，不能发送原协助说明')
        note.update(status='intent', prepared_ref=snapshot['source_ref'])
        jira_collect.require_safe(project_rules.load_admission(station=base), note, 'Jira 协助说明')
        request = quality_write.native_comment_request(note)
        with project_selection.dispatch(base, issue, record['request']['issue_id']):
            result = save_receipt(base, state, record)
        return {**result, 'native_request': request, 'conditions': {
            'jira_updated': fields['updated'], 'ownership_fields': record['conditions']['ownership_fields'],
            'issue_id': record['request']['issue_id']}}


def locate_comment(snapshot, note, created):
    if created or note.get('comment_id'):
        comment = snapshot.get('comment')
    else:
        # 创建响应丢失时查全分页。不能仅以正文相似、同一作者或最后一条推断。
        comments = snapshot.get('comments')
        if (snapshot.get('comments_complete') is not True or not isinstance(comments, list)
                or any(not isinstance(c, dict) or not isinstance(c.get('author'), dict)
                       or not text(c['author'].get('accountId')) or not c.get('body') for c in comments)):
            raise ValueError('请完整回读原任务评论、作者及正文，未知说明禁止重发')
        matches = [c for c in comments if c['author']['accountId'] == note['author_account_id']
                   and note['delivery_marker'] in json.dumps(c['body'], ensure_ascii=False)]
        if len(matches) != 1:
            raise ValueError('不能唯一定位原协助说明，保持待核实，禁止重发')
        comment = matches[0]
    if (not isinstance(comment, dict) or not text(comment.get('id'))
            or comment['id'] != note.get('comment_id', comment['id'])):
        raise ValueError('协助说明回读缺少原评论 ID 或与原回执不符')
    return comment


def readback_comment(base, issue, document):
    with task_store.task_state_lock(base, execution=False):
        state, record = original_operation(base, issue, document, 'backfill')
        note = record.get('assistance')
        if not note or note['status'] == 'waiting_fields':
            raise ValueError('原操作没有可核实的协助说明，先回读字段')
        if record['status'] != 'intent':
            release_settled_claim(base, record)
            return operation_status(record)
        snapshot = document['snapshot']
        source = snapshot['source_ref']
        result = document.get('result')
        if result == 'not_written':
            rejection = snapshot.get('operation_result', {})
            if (note.get('comment_id') or rejection.get('operation_id') != note['operation_id']
                    or rejection.get('effect') != 'not_written' or not text(rejection.get('source_ref'))):
                raise ValueError('只有原协助说明明确未写入才可结清，不能用查无评论代替')
            note.update(status='not_written', source_ref=rejection['source_ref'])
        else:
            if note['status'] == 'ready':
                raise ValueError('尚未准备发送协助说明，请先执行 backfill-comment-prepare')
            comment = locate_comment(snapshot, note, result == 'created')
            if result == 'created':
                # 即使创建响应含正文也只保存 ID；作者和正文须另行原生回读。
                if note['status'] == 'created':
                    return operation_status(record)
                note.update(status='created', comment_id=comment['id'], created_ref=source)
            else:
                if source == note.get('created_ref'):
                    raise ValueError('请按原评论 ID 独立回读，不能复用创建响应')
                author = comment.get('author')
                if not isinstance(author, dict) or author.get('accountId') != note['author_account_id']:
                    raise ValueError('协助说明作者与原 Jira 登录用户不符')
                body = comment.get('body')
                payload = {'id': 'assistance', 'operation_id': note['operation_id'],
                           'comment_id': comment['id'], 'source_ref': source, 'site': note['site'],
                           'issue_key': issue, 'author_account_id': author['accountId'], 'body': body,
                           'body_representation': 'literal-adf-v1' if isinstance(body, dict) else 'literal-html-v1'}
                quality_write.reduce({'publications': {'assistance': note}},
                                     {'action': 'readback', 'payload': payload}, {}, {})
        jira_collect.require_safe(project_rules.load_admission(station=base), note, 'Jira 协助说明回执')
        if note['status'] != 'created':
            record.update(status='verified', readback_ref=note['field_readback_ref'])
        return save_receipt(base, state, record)


def command(base, issue, action, path):
    task_store.validate_issue_key(issue)
    if action == 'backfill-status':
        with task_store.task_state_lock(base, execution=False):
            return {'operations': [operation_status(row) for row in load(base)['operations'].values()
                                   if row['request']['issue_key'] == issue and operation_kind(row) == 'backfill']}
    document = project_rules.read_json_object(Path(path))
    if action == 'backfill-comment-prepare':
        return prepare_comment(base, issue, document)
    if action == 'backfill-comment-readback':
        return readback_comment(base, issue, document)
    kind, step = action.split('-', 1)
    if step == 'plan':
        with task_store.task_state_lock(base, execution=False):
            if kind == 'merged':
                from workflow import jira_merged
                task = task_store.read_task(base)
                if task and task['issue_key'] != issue:
                    raise ValueError('此工位正处理另一个任务，请在对应工位核对合并交付')
                return jira_merged.plan(base, issue, document, task)
            return plan(base, issue, document)
    if step == 'prepare':
        return prepare(base, issue, document, kind=kind)
    return readback(base, issue, document, kind=kind)

"""Prepare and read back authorized Jira fact edits without establishing a task run."""
import copy
import json
import re
from pathlib import Path

from workflow import execution, issue_routing, jira_collect, jira_ownership, jira_watermark, project_rules, quality, task_store
from workflow.acceptance_checklist import instant, proof, text


COMPATIBILITY_CONTRACT = "contracts/jira-backfill-state-v1.json"
MERGED_CONTRACT = "contracts/jira-external-merged-v1.json"


def state_path(base):
    return task_store.state_path(base) / 'jira-backfill.json'


def load(base):
    path = state_path(base)
    if path.is_symlink() or path.exists() and not path.is_file():
        raise ValueError('Jira 补录回执不是受管普通文件')
    if not path.exists():
        return {'schema_version': 1, 'operations': {}}
    state = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(state, dict) or state.get('schema_version') != 1 or not isinstance(state.get('operations'), dict)
            or any(not isinstance(row, dict) or row.get('status') not in ('intent', 'verified', 'not_written') or row.get('operation_id') != key
                   or row.get('kind', 'backfill') not in ('backfill', 'merged')
                   or row.get('request_digest') != quality.digest(row.get('request'))
                   or row.get('record_digest') != quality.digest({k: v for k, v in row.items()
                       if k not in ('record_digest', 'status', 'readback_ref', 'release_control_digest')})
                   for key, row in state['operations'].items())):
        raise ValueError('Jira 补录回执损坏；保留原记录核对')
    return state


def require_no_pending(base):
    for row in load(base)['operations'].values():
        if row['status'] == 'intent':
            kind = row.get('kind', 'backfill')
            raise ValueError('Jira 写入 %s 结果待核实；先执行 %s-readback' % (row['operation_id'], kind))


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


def rollback_problem(base, *, merged_only=False):
    operations = load(base)['operations']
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
    for entry in entries:
        content = entry['text'] + '\n来源 ' + entry['source_ref']
        addition = [{'type': 'paragraph', 'content': [{'type': 'text', 'text': line}]}
                    for line in content.splitlines() if line.strip()]
        original = output['content']
        if not any(original[i:i + len(addition)] == addition for i in range(len(original))):
            original.extend(addition)
    return output


def contains_edit(expected, observed, schema, field):
    if jira_collect.field_matches(expected, observed, schema, field):
        return True
    if not isinstance(observed, dict) or set(observed) != set(expected) or not isinstance(observed.get('content'), list):
        return False
    # A later append can retain the full original document and all facts of this operation.
    prefix = observed['content'][:len(expected['content'])]
    return dict(observed, content=prefix) == expected


def snapshot_identity(base, issue, snapshot):
    profile = project_rules.load_profile(station=base)
    binding = issue_routing.resolve(profile, issue, snapshot)
    return profile, {'site': profile['jira']['site'].rstrip('/'), 'issue_id': binding['issue_id'],
                     'issue_key': issue, 'issue_type_id': binding['issue_type_id']}, binding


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
        spec_field = spec['fields'][name]
        matches = [key for key, row in metadata.items() if row.get('name') in spec_field['aliases']]
        key = spec_field.get('jira_id') or (matches[0] if len(matches) == 1 else None)
        meta = metadata.get(key, {})
        schema = meta.get('schema', {})
        observed, current = jira_collect.field_value(fields, key)
        value = entry['value']
        if (not key or not observed or 'set' not in meta.get('operations', [])
                or not jira_collect.valid_value(value, schema, meta.get('allowedValues', []))):
            unavailable[name] = '缺少原生可编辑字段回读，或补充值与当前表单选项不符'
        elif jira_collect.field_matches(value, current, schema, key):
            continue
        elif jira_collect.present(current):
            unavailable[name] = '已有不同的字段值，请沿现有字段确认入口处理'
        else:
            edits[key] = (current, value, schema)
    return edits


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
    for logical, entries in sorted(proposals.items()):
        name = mappings[logical]
        key = (spec['fields'].get(name) or {}).get('jira_id', name)
        if (not isinstance(entries, list) or not entries or any(not isinstance(entry, dict)
                or set(entry) != {'text', 'source_ref'} or not all(text(v) for v in entry.values())
                for entry in entries)):
            raise ValueError('每项事实需要可核实内容与来源')
        field = (snapshot.get('field_metadata') or {}).get(key) or {}
        observed, current = jira_collect.field_value(fields, key)
        if (not observed or 'set' not in field.get('operations', [])
                or field.get('schema', {}).get('type') != 'string'
                or field.get('schema', {}).get('custom') != 'com.atlassian.jira.plugin.system.customfieldtypes:textarea'):
            unavailable[logical] = '缺少原生字段值或当前可编辑的 Jira 多行文本元数据'
            continue
        # The three factual sections can target the same Jira field.
        try:
            updated_value = append_facts(after.get(key, current), entries)
        except ValueError as error:
            unavailable[logical] = str(error)
            continue
        before[key] = current
        after[key] = updated_value
        material[key] = field['schema']
    for key in list(after):
        if before[key] == after[key]:
            del before[key], after[key], material[key]
    for key, (previous, result, schema) in structured_value_edits(spec, configuration, binding, snapshot, values, unavailable).items():
        before[key], after[key], material[key] = previous, result, schema
    request = {**identity, 'fields': after}
    markers = {key: {k: v for k, v in row.items() if k != 'source_ref'} for key, row in
               jira_watermark.field_observations(snapshot, profile['jira']['takeover_watermark']).items()}
    conditions = {'before': before, 'jira_updated': updated, 'ownership_fields': markers,
                  'handoff': snapshot.get('previous_takeover')}
    context = {'request': request, 'conditions': conditions, 'field_schema': material,
               'actor': actor, 'facts': proposals, 'unavailable': unavailable}
    if values:
        context['values'] = values
    jira_collect.require_safe(safe, context, 'Jira 独立补录')
    return {**context, 'digest': quality.digest(context)}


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
                    or original.get('kind', 'backfill') != kind):
                raise ValueError('已有 Jira 写入编号绑定另一项操作')
            return {'status': original['status'], 'operation_id': key, 'native_request': None}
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
            observed = {key: value['value'] for key, value in current['conditions']['ownership_fields'].items()}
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
        jira_collect.require_safe(project_rules.load_admission(station=base), record, 'Jira 发送意图')
        record.update(record_digest=quality.digest(record), status='intent')
        identity = execution.enter(base, coordination=False)
        state['operations'][key] = record
        task_store._write_json_atomic(state_path(base), state)
        execution.touch(base, identity)
        return {'status': 'intent', 'operation_id': key, 'native_request': record['request'],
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


def readback(base, issue, document, *, kind='backfill'):
    with task_store.task_state_lock(base, execution=False):
        state = load(base)
        key = document['operation_id']
        record = state['operations'].get(key)
        if record is None:
            raise ValueError('没有原 Jira 写入意图')
        if record.get('kind', 'backfill') != kind:
            raise ValueError('回读入口与原 Jira 写入类型不符')
        snapshot = document['snapshot']
        _, identity, _ = snapshot_identity(base, issue, snapshot)
        if any(record['request'][name] != value for name, value in identity.items()):
            raise ValueError('Jira 写入回读站点或任务身份不符')
        if record['status'] != 'intent':
            release_settled_claim(base, record)
            return {'status': record['status'], 'operation_id': key, 'readback_ref': record['readback_ref']}
        fields = snapshot['issue']['fields']
        source_ref = snapshot['source_ref']
        observed = instant(fields.get('updated'))
        before = instant(record['conditions']['jira_updated'])
        def not_written():
            rejection = snapshot.get('operation_result', {})
            return (rejection.get('operation_id') == key and rejection.get('effect') == 'not_written'
                    and text(rejection.get('source_ref')))

        if kind == 'merged':
            from workflow import jira_merged
            result = document.get('result')
            if (result == 'not_written' and not not_written()) or not jira_merged.readback(record, snapshot, result):
                raise ValueError('Jira 转换结果未核实或状态不匹配；保留原操作，禁止盲目重发')
            new_status = 'not_written' if result == 'not_written' else 'verified'
        elif document.get('result') == 'not_written':
            if (not not_written() or observed < before
                    or any(jira_collect.field_value(fields, name) != (True, value)
                           for name, value in record['conditions']['before'].items())):
                raise ValueError('需要原操作明确未写入依据及写前字段完整回读')
            new_status = 'not_written'
        else:
            if observed <= before or any(not jira_collect.field_value(fields, name)[0] or not contains_edit(
                    value, jira_collect.field_value(fields, name)[1], record['field_schema'][name], name)
                    for name, value in record['request']['fields'].items()):
                raise ValueError('补录字段回读不完整、不匹配或未晚于写前；保留原操作，禁止盲目重发')
            new_status = 'verified'
        jira_collect.require_safe(project_rules.load_admission(station=base), source_ref, 'Jira 补录回读来源')
        execution.enter(base, coordination=False)
        record.update(status=new_status, readback_ref=source_ref)
        if record['release_on_finish']:
            record['release_control_digest'] = execution.status(base)['control_digest']
        task_store._write_json_atomic(state_path(base), state)
        release_settled_claim(base, record)
        return {'status': new_status, 'operation_id': key, 'readback_ref': source_ref}


def command(base, issue, action, path):
    task_store.validate_issue_key(issue)
    document = project_rules.read_json_object(Path(path))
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

"""Immutable result views and explicit adoption, independent of tool completion order."""
from copy import deepcopy
import re
from .models import AnalysisError, digest

SELECTION_FIELDS = ('captureRef', 'stepId', 'batchId', 'resultSetId', 'columnNames', 'rowIndices',
                    'bindingRef', 'executionPeriod', 'observationId', 'cellKeys',
                    'preparedTargets', 'targetDimensions', 'includeFormulaDependencies', 'grain')


class _SourceInputs:
    """Reuse a verified immutable snapshot only within one directory operation.

    Column/row choices still receive their own selection checks. No mutable
    receipt or validation result is shared across turns, owners or calls.
    """
    def __init__(self, turn):
        self.service = turn.service
        self.captures, self.receipts, self.tables = {}, {}, {}

    def capture(self, ref):
        if ref not in self.captures:
            self.captures[ref] = self.service.store.get_capture(self.service.owner, ref)
        return self.captures[ref]

    def batch(self, selection):
        from .adapters.budget_v2 import receipt_from_capture
        from .adapters.budget_batch import tables, validate, selection_scope, result_ranges
        from .adapters.budget_exact import view
        ref = selection['captureRef']
        capture = self.capture(ref)
        if ref not in self.receipts:
            self.receipts[ref] = receipt_from_capture(capture)
        receipt = self.receipts[ref]
        key = (ref, selection.get('stepId'), selection['batchId'])
        if key not in self.tables:
            matches = [(step, table) for step, table, _ in tables(receipt)
                       if step == key[1] and table.get('batchId') == key[2]]
            if len(matches) != 1:
                raise AnalysisError('UNKNOWN_BATCH', '请使用 selectors 返回的 stepId 与 batchId。')
            step, table = matches[0]
            validate(capture, receipt, step, table)
            table = view(table)
            self.tables[key] = (table, result_ranges(receipt, step, table))
        table, ranges = self.tables[key]
        columns, rows = selection_scope(selection, table)
        return receipt, table, columns, rows, ranges


def _record(turn, selection, inputs):
    selected = {key: deepcopy(selection[key]) for key in SELECTION_FIELDS if key in selection}
    capture = inputs.capture(selected['captureRef'])
    row_count, label, grain, contexts = None, '', selected.get('grain'), []
    if 'resultSetId' in selected:
        from .empty_sources import result
        _, item = result(capture, selected)
        row_count, grain = 0, item.get('grain', [])
        contexts = [deepcopy(item.get('context', {}))]
        label = ' / '.join(term.get('term', '') for term in item.get('resolvedTerms', [])) or '查询结果'
    elif 'batchId' in selected:
        receipt, table, columns, rows, ranges = inputs.batch(selected)
        selected['columnNames'] = sorted(columns)
        if len(columns) != 1:
            raise AnalysisError('SOURCE_METRIC_SELECTION_REQUIRED', '一个来源视图选择一个实际指标列；多指标分别登记并可一起采用。')
        column = next(iter(columns))
        indices = set(range(table['data']['rowCount'])) if rows is None else set(rows)
        if ranges is not None:
            indices &= ranges.get(column, set())
        row_count = len(indices)
        if row_count != table['data']['rowCount']:
            selected['rowIndices'] = sorted(indices)
        else:
            selected.pop('rowIndices', None)
        grain = grain or [name for name, role in table['columnRoles'].items() if role['kind'] in ('DIMENSION', 'PROPERTY')]
        from .query_lineage import selected_business_rows
        for result, selected_rows in selected_business_rows(receipt, selected):
            label = label or next((row['title'] for row in selected_rows if row.get('title')), '')
            contexts.append(deepcopy(result.get('context', {})))
        label = label or next((item.get('label') or item.get('title') or column
                               for item in table['data']['columns'] if item['name'] == column), column)
    else:
        # Existing precise cell/form selections remain valid; no forced conversion
        # to a batch population and no lost formula/input provenance.
        label = '已选单元格'
        row_count = len(selected.get('cellKeys', [])) or None
        if selected.get('observationId') and selected.get('cellKeys') and capture.get('originalToolName') == 'execute_budget_query':
            from .query_lineage import form_origin_ids
            receipt = inputs.service.sources.for_capture(capture).raw_receipt(capture['response'])
            origins = form_origin_ids(receipt, selected)
            for item in receipt.get('data', {}).get('resultSets', []):
                matched = [r for r in item.get('rows', []) if origins.intersection(r.get('originRefs', []))]
                if matched:
                    label = next((r['title'] for r in matched if r.get('title')), label)
                    grain = grain or item.get('grain')
                    contexts.append(deepcopy(item.get('context', {})))
    record = {'selection': selected, 'label': label, 'rowCount': row_count,
              'grain': grain or [], 'contexts': contexts,
              'question': capture.get('request', {}).get('question', ''),
              'turnKey': capture.get('turnKey'), 'intentRevision': capture.get('intentRevision'),
              'sourceIdentity': {key: capture.get(key) for key in
                                 ('resourceId', 'serverName', 'connectionFingerprint')}}
    return record


def register(turn, selection):
    return turn.service.store.save_source_view(turn.service.owner, _record(turn, selection, _SourceInputs(turn)))


def register_selections(turn, selections, *, _inputs=None):
    inputs = _inputs or _SourceInputs(turn)
    result = []
    for selection in selections:
        columns = selection.get('columnNames')
        if 'batchId' in selection and not columns:
            _, _, columns, _, _ = inputs.batch(selection)
        for column in columns if 'batchId' in selection else (None,):
            result.append(_record(turn, {**selection, **({'columnNames': [column]} if column else {})}, inputs))
    return turn.service.store.save_source_views(turn.service.owner, result)


def report_form_selections(artifact, role='PRIMARY'):
    """Retain only cells used for this role in the published form observation."""
    members = set(artifact.get('scope', {}).get('members' if role == 'PRIMARY' else 'referenceMembers', []))
    used = {}
    for fact in artifact.get('facts', []):
        if (fact.get('inputRole', 'PRIMARY') != role or members and fact.get('objectId') not in members
                or not fact.get('cellKey') or not fact.get('observationId')):
            continue
        for ref in fact.get('captureRefs', ()):
            observations = used.setdefault((ref, fact.get('stepId')), {})
            observations.setdefault(fact['observationId'], set()).add(fact['cellKey'])
    selections = []
    for source in artifact.get('plan', {}).get('selections', []):
        if source.get('role', 'PRIMARY') != role or source.get('batchId') or not source.get('cellKeys'):
            continue
        for obs, keys in used.get((source['captureRef'], source.get('stepId')), {}).items():
            if source.get('observationId', obs) != obs:
                continue
            selected = [key for key in source['cellKeys'] if key in keys]
            if selected:
                selections.append({**deepcopy(source), 'observationId': obs, 'cellKeys': selected})
    return selections


def report_reference_selections(artifact):
    """Recover the exact comparison rows, also for reports saved before this catalogue existed."""
    if artifact.get('publicationState') != 'PUBLISHED':
        return []
    result = report_form_selections(artifact, 'REFERENCE')
    members = set(artifact.get('scope', {}).get('referenceMembers', []))
    rows = {}
    for fact in artifact.get('facts', []):
        if (fact.get('inputRole') != 'REFERENCE' or not fact.get('batchId') or not fact.get('columnName')
                or type(fact.get('rowIndex')) is not int or members and fact.get('objectId') not in members):
            continue
        for ref in fact.get('captureRefs', []):
            key = (ref, fact.get('stepId'), fact['batchId'])
            rows.setdefault(key, {}).setdefault(fact['columnName'], set()).add(fact['rowIndex'])
    for source in artifact.get('plan', {}).get('selections', []):
        if source.get('role') != 'REFERENCE' or not source.get('batchId'):
            continue
        by_column = rows.get((source['captureRef'], source.get('stepId'), source['batchId']), {})
        for col in source.get('columnNames') or by_column:
            indices = by_column.get(col, set())
            if source.get('rowIndices') is not None:
                indices = indices.intersection(source['rowIndices'])
            if indices:
                result.append({**source, 'columnNames': [col], 'rowIndices': sorted(indices)})
    return result


def directory(turn, search=None, offset=0, limit=6, context_refs=None, *, source_ref=None, scope_kind=None,
              include_report_references=False):
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 20:
        raise AnalysisError('INVALID_PAGE', '来源目录使用非负 offset 和 1 至 20 的 limit。')
    selections = []
    report_references = []
    def scope_selections(scope, capture_refs):
        selected = scope.get('selections', [])
        selected_refs = {s['captureRef'] for s in selected}
        refs_needed = (include_report_references or source_ref) and scope.get('basis') != 'INHERITED_SOURCE'
        check_legacy = set(capture_refs) - selected_refs and not any(s.get('cellKeys') for s in selected)
        if scope.get('analysisRef') and (refs_needed or check_legacy):
            try:
                artifact = turn.service.store.get_analysis(turn.service.owner, scope['analysisRef'])
            except AnalysisError as error:
                if error.code != 'NOT_FOUND':
                    raise
            else:
                if refs_needed:
                    report_references.extend((item, scope['analysisRef']) for item in report_reference_selections(artifact))
                # A legacy cell report may carry an unrelated older batch.
                if check_legacy and not selected_refs.intersection(artifact.get('captureRefs', [])):
                    cells = report_form_selections(artifact)
                    if cells:
                        return cells
        if selected or scope.get('basis') != 'UNRESOLVED_QUERY_SUBJECT':
            return selected
        # An ambiguous earlier answer has candidates, not an empty source
        # catalog. Expose only that context's successful result ranges; reading
        # the directory must never pick or adopt one on the model's behalf.
        from types import SimpleNamespace
        from .query_subject import candidates
        return candidates(SimpleNamespace(service=turn.service, state={'queryCaptureRefs': capture_refs}))
    if context_refs is not None:
        known = {item['contextRef']: item for item in turn.state.get('businessContexts', [])}
        if not isinstance(context_refs, list) or any(ref not in known for ref in context_refs):
            raise AnalysisError('UNKNOWN_BUSINESS_CONTEXT', '先从 contexts 目录选择真实上下文。')
        for ref in context_refs:
            record = known[ref]
            selections.extend(scope_selections(record.get('subjectScope', {}), record.get('captureRefs', [])))
    else:
        from .query_subject import candidates
        selections.extend(candidates(turn))
        if turn.state.get('followupContext', {}).get('mode') != 'NEW':
            scope = turn.state.get('inheritedScope', {})
            selections.extend(scope_selections(scope, scope.get('captureRefs', [])))
        selections.extend(item['selection'] for item in turn.state.get('adoptedInputs', []))
    records = {}
    roles = {}
    reference_sources = {}
    diagnostics = []
    inputs = _SourceInputs(turn)
    entries = [(selection, None) for selection in selections]
    entries.extend(report_references)
    for selection, report_ref in entries:
        try:
            for record in register_selections(turn, [selection], _inputs=inputs):
                records[record['sourceRef']] = record
                if report_ref:
                    reference_sources.setdefault(report_ref, set()).add(record['sourceRef'])
                if selection.get('role') and (report_ref or selection.get('sourceRef') == record['sourceRef']):
                    roles.setdefault(record['sourceRef'], set()).add(selection['role'])
        except AnalysisError as error:
            diagnostics.append({'captureRef': selection.get('captureRef'), 'code': error.code})
    items = list(records.values())
    if source_ref is not None:
        items = [item for item in items if item['sourceRef'] == source_ref]
    if scope_kind in ('TASK', 'FORM'):
        field = 'task' if scope_kind == 'TASK' else 'form'
        paths = {}
        for item in items:
            for ctx in item['contexts']:
                code = (ctx.get('target') or {}).get(field + 'Code')
                if code:
                    identity = (tuple(sorted(item['sourceIdentity'].items())), code)
                    paths.setdefault(identity, {'code': code, 'name': ctx.get(field + 'Name') or code,
                                     'sourceRef': item['sourceRef']})
        return list(paths.values())
    if search:
        term = search.casefold()
        # A comparison can reuse its subject from an older query and fetch its
        # reference in the comparison turn. Both belong to that report.
        inherited_ref = turn.state.get('inheritedScope', {}).get('scopeRef')
        contextual_sources = set()
        for context in turn.state.get('businessContexts', []):
            scope = context.get('subjectScope', {})
            selected = (context.get('contextRef') in context_refs if context_refs is not None
                        else bool(inherited_ref and scope.get('scopeRef') == inherited_ref))
            if selected and term in (context.get('request') or '').casefold():
                contextual_sources.update(s['sourceRef'] for s in scope.get('selections', [])
                                          if s.get('role') and s.get('sourceRef') in roles)
                if scope.get('basis') != 'INHERITED_SOURCE':
                    contextual_sources.update(reference_sources.get(scope.get('analysisRef'), ()))
        items = [item for item in items if item['sourceRef'] in contextual_sources
                 or term in (item['label'] + item['question']).casefold()]
    page = items[offset:offset+limit]
    def safe(value):
        return str(value or '').replace('|', '\\|').replace('\n', ' ')[:300]
    def context_label(item):
        return '；'.join(dict.fromkeys(' / '.join(str(value) for value in
            (ctx.get('taskName'), ctx.get('formName'), ctx.get('period'), ctx.get('effectiveDimensions', {}).get('MD_SCENE')) if value)
            for ctx in item['contexts']))
    markdown = ['| 来源引用 | 指标/内容 | 已选行数 | 时期/口径 | 原查询 |', '|---|---|---:|---|---|']
    labels = {'PRIMARY': '主体', 'REFERENCE': '对照', 'STRUCTURE': '结构'}
    for item in page:
        usage = '、'.join(labels[role] for role in labels if role in roles.get(item['sourceRef'], ()))
        title = f"{item['label']}（{usage}）" if usage else item['label']
        markdown.append(f"| {item['sourceRef']} | {safe(title)} | {item['rowCount'] if item['rowCount'] is not None else '按单元格选择'} | {safe(context_label(item))} | {safe(item['question'])} |")
    markdown.extend(['', f'本页 {len(page)} 个，共 {len(items)} 个来源。' + (f'下一页 offset={offset+limit}。' if offset+limit < len(items) else '')])
    if len({role for item in items for role in roles.get(item['sourceRef'], ())}) > 1:
        markdown.append('同一分析可以采用不同来源。引用某组成员时，按该组在原分析中的用途和已选行数选取。')
    sources = [{key: value for key, value in item.items() if key not in ('selection', 'sourceIdentity')} for item in page]
    for row in sources:
        if row['sourceRef'] in roles:
            row['roles'] = sorted(roles[row['sourceRef']])
    return {'viewType': 'result_sources', 'sources': sources, 'markdown': '\n'.join(markdown), 'total': len(items),
            'nextOffset': offset+limit if offset+limit < len(items) else None,
            'diagnostics': diagnostics, 'boundary': '目录不改变采用范围；不能按工具完成顺序选择主体。'}


def followup_directory(turn, search, offset, limit, context_refs):
    from .conversation_context import immediate_result
    anchor = immediate_result(turn.state)
    confirmed = context_refs if context_refs is not None else turn.state.get('selectedContextRefs', [])
    if not anchor and len(confirmed) == 1 and any(
            c.get('contextRef') == confirmed[0] and c.get('kind') == 'DELIVERED'
            for c in turn.state.get('businessContexts', [])):
        anchor = confirmed[0]
    first_lookup = anchor and not search and not offset and (context_refs is None or context_refs == [anchor])
    if first_lookup and context_refs is None and not turn.state.get('queryCaptureRefs'):
        context_refs = [anchor]
    result = directory(turn, search, offset, limit, context_refs, include_report_references=True)
    if not first_lookup:
        return result
    previous = next(c for c in turn.state['businessContexts'] if c['contextRef']==anchor)
    lines = [f"已交付问题「{previous.get('request','')}」，上下文 {anchor}。"]
    ref = previous.get('analysisRef')
    if ref:
        from .formula_tables import analysis_tables
        lines.append(f'可用 AnalysisInspect 读取已交付版本 {ref} 的 facts、derived 或 formulas。')
        try:
            artifact = turn.service.store.get_analysis(turn.service.owner, ref)
            checks = [v for v in artifact.get('derivedValues', ()) if v.get('operator') == 'FORMULA_CHECK' and v.get('formulaTrace')]
            if len(checks) == 1 and not immediate_result(turn.state, regroup_only=True):
                trace = checks[0]['formulaTrace']
                root = next((n for n in trace.get('nodes',()) if n.get('factRef')==trace.get('targetFactRef')), {})
                refs = {root.get('factRef'), *(d.get('factRef') for d in root.get('dependencies',()))} - {None}
                if 1 < len(refs) <= 20:
                    rows = [f for f in artifact['facts'] if f['factId'] in refs]
                    if len(rows) == len(refs):
                        tables = '\n\n'.join(t.markdown(t.rows) for t in analysis_tables(rows))
                        if len(tables) <= 6500:
                            lines.append('上次报告的合计及其直接分项\n'+tables)
                lines.append(f"查看此构成的完整来源，AnalysisInspect 使用 section=formulas、analysisRef={ref}、derivedId={checks[0]['derivedId']}。")
        except AnalysisError as error:
            if error.code == 'NOT_FOUND':
                lines[-1] = '这份报告已过保存期，仍可按目录中的原业务范围查数。'
            else:
                result['diagnostics'].append({'analysisRef':ref,'code':error.code})
    result['markdown'] = '\n\n'.join([*lines,result['markdown']])
    return result


def select(turn, choices, *, require_primary=True):
    from .conversation_context import immediate_result
    if not isinstance(choices, list) or not choices or len(choices) > turn.service.store.limits.max_selections:
        raise AnalysisError('INVALID_SUBJECT_SOURCES', 'subjectSources 使用非空的来源列表；不是全部历史来源的通配符。')
    inputs, identities = [], set()
    for choice in choices:
        if not isinstance(choice, dict) or set(choice) - {'sourceRef', 'role', 'membersFrom'}:
            raise AnalysisError('INVALID_SUBJECT_SOURCES', '来源使用 sourceRef、role 和可选 membersFrom。')
        role = choice.get('role', 'PRIMARY')
        if role not in ('PRIMARY', 'REFERENCE', 'STRUCTURE'):
            raise AnalysisError('INVALID_INPUT_ROLE', '来源用途使用 PRIMARY、REFERENCE 或 STRUCTURE。')
        source = turn.service.store.get_source_view(turn.service.owner, choice.get('sourceRef'))
        if source.get('sourceViewVersion', 1) == 1 and source['selection'].get('batchId'):
            source = register(turn, source['selection'])
        nearest = immediate_result(turn.state) if role == 'PRIMARY' else None
        if nearest:
            record = next(c for c in turn.state['businessContexts'] if c['contextRef'] == nearest)
            anchor = (turn.service.store.get_source_view(turn.service.owner, choice['membersFrom'])
                      if choice.get('membersFrom') else source)
            ref = anchor['selection']['captureRef']
            prior = set(record.get('captureRefs', ())) | {
                s.get('captureRef') for s in (record.get('subjectScope') or {}).get('selections', ())}
            if ref not in prior and ref not in turn.state.get('queryCaptureRefs', ()):
                raise AnalysisError('FOLLOWUP_CONTEXT_MISMATCH', '请选择最近交付结果中的主体来源，或按其成员读取新数据。',
                                    {'contextRef': nearest})
        selection = deepcopy(source['selection'])
        if choice.get('membersFrom'):
            selection = match_members(turn, source, turn.service.store.get_source_view(turn.service.owner, choice['membersFrom']))
            source = register(turn, selection)
        identity = (source['sourceRef'], role)
        if identity in identities:
            raise AnalysisError('DUPLICATE_INPUT', '同一来源和用途不重复采用。')
        identities.add(identity)
        input_ref = 'input_' + digest([source['sourceRef'], role, choice.get('membersFrom')])[:24]
        selection.update(role=role, inputRef=input_ref, sourceRef=source['sourceRef'],
                         selectionReason=turn.state.get('goal') or turn.state.get('request') or '明确采用来源')
        inputs.append({'inputRef': input_ref, 'sourceRef': source['sourceRef'], 'role': role,
                       **({'baseSourceRef': choice['sourceRef']} if choice.get('membersFrom') else {}),
                       'membersFrom': choice.get('membersFrom'), 'selection': selection,
                       'label': source['label'], 'rowCount': source['rowCount'], 'contexts': source['contexts']})
    if require_primary and not any(item['role'] == 'PRIMARY' for item in inputs):
        raise AnalysisError('PRIMARY_INPUT_REQUIRED', '分析至少明确采用一个主体来源。')
    if any(item['role'] == 'REFERENCE' and item['selection'].get('batchId') for item in inputs):
        from .followup_scope import regroup_subject, validate_regroup_references
        validate_regroup_references(turn, (item['selection'] for item in inputs), regroup_subject(turn))
    return inputs


def input_identity(inputs):
    """Only immutable source selection and its role define a data input set.

    Goal text, selection explanations, display labels and declaration order do
    not change the facts. Keep them out of readiness/concurrency fingerprints.
    """
    return sorted(digest({
        **{key: item.get(key) for key in ('sourceRef', 'inputRef', 'role', 'membersFrom')},
        'selection': {key: item['selection'][key] for key in SELECTION_FIELDS if key in item['selection']}
    }) for item in inputs)


def adopt_analysis(turn, artifact):
    """An explicit report reference adopts its complete frozen inputs, not a metric preview."""
    selections = artifact.get('plan', {}).get('selections') or []
    if not selections:
        raise AnalysisError('REPORT_INPUTS_UNAVAILABLE', '报告没有可重新采用的来源选择；仍可按 analysisRef 读取和续审原报告。')
    groups = {}
    for selection in selections:
        groups.setdefault(selection.get('role', 'PRIMARY'), []).append(selection)
    choices = []
    for role, group in groups.items():
        choices.extend({'sourceRef': item['sourceRef'], 'role': role}
                       for item in register_selections(turn, group))
    install(turn, select(turn, choices))
    turn.state['adoptedReportRef'] = artifact['analysisRef']
    progress = {}
    if artifact.get('reportDelivery'):
        from .report_review import current_delivery
        saved = current_delivery(turn.service.store, turn.service.owner, artifact['reportDelivery'])
        review = saved.get('review') or {}
        progress = {'reviewStatus': saved.get('semanticReview'), 'completedParts': review.get('completedPartCount'),
                    'totalParts': len(review.get('parts', []))}
    return {'analysisRef': artifact['analysisRef'], 'sourceCount': len(choices),
            'factCount': len(artifact.get('facts', [])), 'roles': sorted(groups), **progress,
            'meaning': '已采用该报告完整的冻结来源，保留行列、粒度和用途；没有取数或重算。'}


def selection_identity(turn, selections):
    """Compare actual selections before/after indexing a delivered result.

    A multi-column Build becomes one source view per metric in the next turn.
    Normalize both through the same immutable receipt, without adopting inputs
    or writing source views merely to validate an existing artifact.
    """
    inputs, identities = _SourceInputs(turn), []
    for selection in selections:
        columns = selection.get('columnNames')
        if 'batchId' in selection and not columns:
            _, _, columns, _, _ = inputs.batch(selection)
        for column in columns if 'batchId' in selection else (None,):
            record = _record(turn, {**selection, **({'columnNames': [column]} if column else {})}, inputs)
            identities.append(digest({'selection': record['selection'],
                                      'role': selection.get('role', 'PRIMARY')}))
    return sorted(identities)


def input_version(turn, inputs):
    identity = input_identity(inputs)
    if identity == input_identity(turn.state.get('adoptedInputs', [])) and turn.state.get('inputSetVersion'):
        # A saved conversation may already own an artifact with this version.
        # Unchanged facts keep that identity when the analysis goal is reworded.
        return turn.state['inputSetVersion']
    saved = {record['inputSetVersion'] for record in turn.state.get('businessContexts', [])
             if record.get('inputSetVersion') and input_identity(record.get('adoptedInputs', [])) == identity}
    if len(saved) == 1:
        return saved.pop()
    return digest(identity)


def _scene_matches(caption, row):
    from .dimension_scopes import scenario_name
    return not caption or scenario_name(caption) in {scenario_name(row.get(key, {}).get('MD_SCENE'))
                                                      for key in ('dimensions', 'dimensionNames')}


def composition_scene(state):
    """A shared scenario applies to the value roots of a composition, independently of its template."""
    primary = [o for o in state.get('objectives', []) if o.get('role', 'PRIMARY') == 'PRIMARY']
    if (not primary or any(o.get('capability') != 'DATA_COMPOSITION' for o in primary)
            or state.get('comparisonPlan') or state.get('allocationHistory')):
        return None
    intent = state.get('queryIntent') or {}
    caption = (intent.get('scenario') or '').strip()
    question = state.get('request', '')
    for key in ('task', 'form'):
        if intent.get(key):
            question = question.replace(intent[key], '')
    # A query can legitimately ask for different scenarios for different targets.
    explicit = set(re.findall(r'(?:预算|预计|实际)(?!数?(?:表|系统|任务|科目|编制))', question))
    if len(explicit) > 1:
        return None
    if not caption and len(explicit) == 1 and all(next(iter(explicit)) in o.get('question', '') for o in primary):
        caption = next(iter(explicit))
    if not caption or re.search(r'[,，、和与/]|对比', caption):
        return None
    if explicit and not _scene_matches(caption, {'dimensionNames': {'MD_SCENE': next(iter(explicit))}}):
        return None
    return caption


def bind_composition_scene(state, request):
    scene = composition_scene(state)
    draft = request.get('intentDraft') or {}
    if not scene or not draft.get('targets') or (request.get('basis') or {}).get('kind', 'INTENT') != 'INTENT':
        return
    if any((s.get('dimensionHint') or '').lower() in ('情景', '场景', '本期情景', 'md_scene')
           for s in draft.get('dimensionScopes', [])):
        return
    question = state.get('request', '')
    term = next((t for t in (scene, scene.removesuffix('数').removesuffix('值')) if t and t in question), None)
    if not term:
        return
    shared = draft.setdefault('sharedConditions', [])
    # A year qualifier locates the period and cannot form part of the scenario member name.
    for phrase in shared:
        if phrase.get('text') in ('全年' + term, '年度' + term):
            phrase.update(text=term, sourceText=term)
    def binds(phrases):
        return any(_scene_matches(term, {'dimensionNames': {'MD_SCENE': p.get('text')}}) for p in phrases)
    if not binds(shared) and not all(binds(t.get('businessPhrases', [])) for t in draft['targets']):
        shared.append({'text': term, 'sourceText': term})


def _followup_period(caption):
    from .budget_period_selection import annual_caption_year
    from .period_trends import period_code
    year = annual_caption_year(caption)
    if caption and len(caption) == 4 and caption.isascii() and caption.isdigit():
        year = int(caption)
    return f'{year:04}N0001' if year else period_code(caption)


def _single_followup_metric(state):
    intent = state.get('queryIntent') or {}
    context = state.get('followupContext') or {}
    decision = (state.get('intentDecisions') or {}).get('metric') or {}
    if (state.get('mode') == 'DIRECT' and context.get('mode') == 'CONTINUE'
            and not state.get('comparisonPlan') and len(state.get('queryTargets') or ()) == 1
            and ('metric' in context.get('changedFields', ()) or decision.get('operation') == 'SET')):
        return intent.get('metric')


def _covers_metric(result, caption):
    from .business_tables import result_metric
    from .formula_labels import short_caption
    from .scope_changes import qualified_member_caption

    label = result_metric(result, {})
    names = {label} if label else set()
    for term in result.get('resolvedTerms') or ():
        # A dictionary synonym belongs to the business measure only if its canonical name
        # is the measure actually returned in this result set.
        if term.get('label') and short_caption(term['label']) == label:
            names.update(name for name in (term.get('term'), term['label']) if name)
    form = (result.get('context') or {}).get('formName')
    return caption in names or any(qualified_member_caption(caption, form, name) for name in names)


def _covers_followup(capture, selection, conditions):
    """Only native facts in this view can prove its value scenario and its data period."""
    from .adapters.budget_v2 import receipt_from_capture
    from .budget_period_selection import literal_month_range
    from .query_lineage import selected_business_rows
    if capture.get('originalToolName') != 'execute_budget_query':
        return False
    requested = conditions.get('period')
    period = _followup_period(requested)
    interval = literal_month_range(requested, requested) if requested else None
    months = ({f"{interval['start']['year']}Y{m:04}" for m in
               range(interval['start']['period'], interval['end']['period'] + 1)} if interval else set())
    if requested and not (period or months):
        return False
    found = False
    receipt = receipt_from_capture(capture)
    observed = (selected_business_rows(receipt, selection) if selection is not None else
                ((rs, rs.get('rows') or []) for rs in receipt.get('data', {}).get('resultSets', [])))
    for result, rows in observed:
        if conditions.get('metric') and not _covers_metric(result, conditions['metric']):
            return False
        if not rows or any(row.get('valueState') not in ('PRESENT', 'NULL', 'NO_DATA') for row in rows):
            return False
        if any(not _scene_matches(conditions.get('scenario'), row) for row in rows):
            return False
        codes = {row.get('dataPeriod') or row.get('dimensions', {}).get('DATATIME') for row in rows}
        if months and codes != months:
            return False
        if period and codes != {period}:
            # An annual request may legitimately return quarters or months. A
            # filtered subset of those facts cannot stand in for the whole result.
            groups = (result.get('context', {}).get('dataPeriodSelection') or {}).get('groups', [])
            groups = [group for group in groups if group.get('requestedPeriod') == period]
            ids = {ref for group in groups for ref in group.get('selectedFactIds', [])}
            if not ids or ids != {row['factId'] for row in rows}:
                return False
        found = True
    return found


def stale_followup_fact_view(state, capture, receipt):
    """A frozen comparison operand cannot supply a newly requested value at different coordinates."""
    if (state.get('mode') != 'DIRECT' or state.get('comparisonPlan') or receipt.get('status') != 'SUCCEEDED'
            or ((capture.get('request') or {}).get('basis') or {}).get('kind') != 'FACTS'):
        return False
    conditions = dict((state.get('releasedHistorySources') or {}).get('conditions') or {})
    if metric := _single_followup_metric(state):
        conditions['metric'] = metric
    context = state.get('followupContext') or {}
    if context.get('mode') == 'CONTINUE' and len(state.get('queryTargets') or ()) == 1:
        intent = state.get('queryIntent') or {}
        for field in ('period', 'scenario'):
            if field in context.get('changedFields', ()) and intent.get(field):
                conditions[field] = intent[field]
    if not conditions:
        return False
    try:
        return not _covers_followup(capture, None, conditions)
    except AnalysisError:
        return True


def reconcile_history_inputs(turn, *, explicit=False):
    """Retain scope anchors while replacing amounts when a continued question changes coordinates."""
    state = turn.state
    context = state.get('followupContext', {})
    if context.get('mode') != 'CONTINUE':
        return
    current = state.get('queryIntent', {})
    changed = set(context.get('changedFields', []))
    changed.update(k for k, decision in state.get('intentDecisions', {}).items() if decision['operation'] == 'SET')
    metric = _single_followup_metric(state)
    if not metric and not changed.intersection(('period', 'scenario')):
        return
    conditions = {key: current[key] for key in ('period', 'scenario') if current.get(key)}
    if metric:
        conditions['metric'] = metric
    if not conditions:
        return
    selected = set(state.get('selectedContextRefs') or [state.get('activeBusinessContextRef')])
    history = {item['sourceRef'] for record in state.get('businessContexts', []) if record['contextRef'] in selected
               for item in record.get('adoptedInputs', [])}
    groups = state.get('adoptedInputs', [])
    # Explicit operands have independent roles/periods. A global intent is not
    # the selector for each side of a comparison or for a referenced report.
    if (not history or not groups or state.get('adoptedReportRef') or
            any(item['use'] in ('REPORT', 'FACTS') for item in state.get('historyReferences', [])) or
            explicit and (len(groups) > 1 or any(i.get('role') == 'REFERENCE' for i in state.get('objectives', [])))):
        return
    dropped = []
    for item in groups:
        if item['role'] == 'STRUCTURE' or item['sourceRef'] not in history:
            continue
        try:
            capture = turn.service.store.get_capture(turn.service.owner, item['selection']['captureRef'])
            if _covers_followup(capture, item['selection'], conditions):
                continue
        except AnalysisError as error:
            if error.code != 'NOT_FOUND':
                raise
        dropped.append(item)
    if not dropped:
        return
    info = {'conditions': conditions, 'sourceRefs': [i['sourceRef'] for i in dropped],
            'inputRefs': [i['inputRef'] for i in dropped],
            'captureRefs': list(dict.fromkeys(i['selection']['captureRef'] for i in dropped)), 'nextTool': 'execute_budget_query',
            'next': '按本轮确认的指标、机构、时期和情景重新取数，再用新回执查询数据构成或交付。'}
    if explicit or any(i.get('sourceRef') in info['sourceRefs'] for i in state.get('objectives', [])):
        raise AnalysisError('FOLLOWUP_SOURCE_MISMATCH', '所选历史金额与本轮确认的指标、时期或情景不符。', info)
    kept = [i for i in groups if i not in dropped]
    if not any(i['role'] == 'PRIMARY' for i in kept):
        kept = []
    install(turn, kept)
    if not kept:
        state.pop('selectedResultScope', None)  # original member/form anchors remain in inheritedScope
        state.pop('inputSetVersion', None)
    state['releasedHistorySources'] = info
    return info


def validate_current_amounts(state, data):
    scene = composition_scene(state)
    if scene:
        for fact in data.get('facts', []):
            if (fact.get('inputRole', 'PRIMARY') == 'PRIMARY' and (fact.get('formulaTarget') or fact.get('batchId'))
                    and (fact.get('dimensions') or {}).get('MD_SCENE') and not _scene_matches(scene, fact)):
                raise AnalysisError('COMPOSITION_SCENARIO_MISMATCH', '本轮数据构成的主体情景与来源回执不一致。沿用目标和时期，按确认的情景重新取数及展开构成。',
                                    {'requestedScenario': scene, 'returnedScenario': fact['dimensions']['MD_SCENE'],
                                     'factRef': fact.get('factId')})
    released = state.get('releasedHistorySources')
    if not released:
        return
    from .budget_period_selection import contains
    stale_inputs = set(released['inputRefs'])
    captures = set(released['captureRefs'])
    conditions = released['conditions']
    period = _followup_period(conditions.get('period'))
    amounts = []
    for fact in data.get('facts', []):
        memberships = fact.get('inputMemberships') or [fact]
        primary = [m for m in memberships if m.get('inputRole', 'PRIMARY') == 'PRIMARY']
        if not primary:
            continue
        if any(m.get('inputRef') in stale_inputs for m in primary):
            raise AnalysisError('FOLLOWUP_SOURCE_MISMATCH', '此分析仍采用已替换的历史主体金额。', released)
        if any(m.get('inputPurpose', 'VALUES') == 'VALUES' for m in primary):
            amounts.append(fact)
    if amounts and all(f.get('captureRefs') and set(f['captureRefs']) <= captures for f in amounts):
        # A different selection inside the same immutable receipt may be valid.
        if not any((not period or contains(period, f.get('dataPeriod') or f.get('dimensions', {}).get('DATATIME')))
                   and _scene_matches(conditions.get('scenario'), f) for f in amounts):
            raise AnalysisError('FOLLOWUP_SOURCE_MISMATCH', '历史主体金额的时期或情景与本轮不符。', released)


def install(turn, inputs):
    turn.state['sourceAdoptionTurnKey'] = turn.state.get('turnKey')
    changed = input_identity(inputs) != input_identity(turn.state.get('adoptedInputs', []))
    version = input_version(turn, inputs)
    turn.state['adoptedInputs'] = deepcopy(inputs)
    turn.state['inputSetVersion'] = version
    turn.state['selectedResultScope'] = {'selections': [deepcopy(item['selection']) for item in inputs],
                                         'inputSetVersion': turn.state['inputSetVersion']}
    if not changed:
        return
    # New input sets never inherit readiness or calculations of a replaced set.
    from .prepared_inputs import clear_formula_inputs
    clear_formula_inputs(turn.state)
    for key in ('analysisRef', 'formulaBase', 'report', 'hostCloseout', 'adoptedReportRef', 'releasedHistorySources'):
        turn.state.pop(key, None)


def member_dimensions(table, columns, receipt, explicit=None):
    """Entity tuples use declared ranges/varying dimensions, not a metric's fixed coordinates."""
    if any(role['kind'] == 'PROPERTY' for role in table['columnRoles'].values()):
        raise AnalysisError('COHORT_DETAIL_REQUIRED', '属性分组不能代替成员身份；沿用企业等实体需选择实际成员明细。')
    available = {name for name, role in table['columnRoles'].items() if role['kind'] == 'DIMENSION'}
    declared_dimensions = set(available)
    available -= {'DATATIME', 'MD_SCENE', 'MD_STAGE'}
    metrics = [metric for metric in table.get('metrics', []) if metric.get('name') in columns]
    fixed_cells = set().union(*(set(metric.get('cellDimensions', {})) for metric in metrics))
    available -= fixed_cells
    if explicit:
        if set(explicit) - declared_dimensions:
            raise AnalysisError('COHORT_DETAIL_REQUIRED', '指定粒度含有非实体维度，不能静默删去后改变成员口径。')
        dimensions = set(explicit) & available
        if not dimensions:
            raise AnalysisError('COHORT_DETAIL_REQUIRED', '来源只有指标或时期情景坐标，没有可沿用的实体成员。')
        return sorted(dimensions)
    names = [column['name'] for column in table['data']['columns']]
    rows = table['data']['rows']
    varying = {name for name in available if len({row[names.index(name)] for row in rows}) > 1}
    ranged = {item.get('dimCode') for item in receipt.get('data', {}).get('scopeResolution', [])
              if item.get('status') == 'RESOLVED'} & available
    dimensions = varying | ranged
    if not dimensions and len(available) == 1:
        dimensions = available
    if not dimensions:
        raise AnalysisError('COHORT_DIMENSIONS_REQUIRED', '来源没有唯一可确认的实体维度；需使用有明确成员范围的明细结果，不能将指标坐标当作成员。')
    return sorted(dimensions)


def match_members(turn, source, cohort):
    from .batch_scope import selected_tables
    service = turn.service
    selections = [source['selection'], cohort['selection']]
    if any('batchId' not in item for item in selections):
        raise AnalysisError('COHORT_DETAIL_REQUIRED', '沿用成员需要有真实维度身份的明细来源。')
    captures = {item['captureRef']: service.store.get_capture(service.owner, item['captureRef']) for item in selections}
    if source['sourceIdentity'] != cohort['sourceIdentity']:
        raise AnalysisError('COHORT_DOMAIN_MISMATCH', '成员来源的连接或粒度不同，不能按名称或相同编码猜测对应关系。')
    def members(record):
        selection = record['selection']
        _, table, _, selected_columns, indices = next(selected_tables(captures, [selection]))
        columns = [column['name'] for column in table['data']['columns']]
        adapter = service.sources.for_capture(captures[selection['captureRef']])
        receipt = adapter.receipt(captures[selection['captureRef']])
        grain = member_dimensions(table, selected_columns, receipt, selection.get('grain'))
        if not grain or any(dim not in columns or '__' in dim for dim in grain):
            raise AnalysisError('COHORT_DETAIL_REQUIRED', '属性分组不能代替成员身份。')
        domains = {}
        for dim in grain:
            values = {metric.get('dimensionModels', {}).get(dim) for metric in table.get('metrics', [])
                      if metric.get('name') in selected_columns}
            values.discard(None)
            if not values:
                values = {entry.get('valueDomain') for entry in receipt.get('data', {}).get('dimensionCatalog', [])
                          if entry.get('dimCode') == dim and entry.get('valueDomain')}
            if len(values) != 1:
                raise AnalysisError('COHORT_DOMAIN_MISMATCH', '成员维度缺少唯一的真实值域证明。', {'dimension': dim})
            domains[dim] = next(iter(values))
        namespace = digest([adapter.member_namespace(captures[selection['captureRef']], '|'.join(grain)), domains])
        result = {}
        for index in range(table['data']['rowCount']) if indices is None else indices:
            row = table['data']['rows'][index]
            key = (namespace, *(str(row[columns.index(dim)]) for dim in grain))
            result.setdefault(key, []).append(index)
        return namespace, result
    source_domain, available = members(source)
    cohort_domain, required = members(cohort)
    if source_domain != cohort_domain:
        raise AnalysisError('COHORT_DOMAIN_MISMATCH', '来源必须具有相同的实体维度和真实值域，不按相同编码猜测关联。')
    missing = set(required) - set(available)
    if missing:
        raise AnalysisError('COHORT_MEMBERS_MISSING', '目标来源缺少部分已选成员；保留缺口，不将交集冒充完整共同范围。',
                            {'missingMemberCount': len(missing), 'sourceRef': source['sourceRef']})
    return {**source['selection'], 'rowIndices': sorted(index for key in required for index in available[key])}


def query_basis(turn, origin, request):
    """Translate an opaque host ref into immutable native evidence, never model codes."""
    basis = request.get('basis')
    if not basis or 'sourceRef' not in basis:
        return request
    if basis.get('kind') not in ('FACTS', 'MEMBERS'):
        raise AnalysisError('INVALID_QUERY_BASIS', '只有 FACTS 或 MEMBERS 使用来源引用。')
    source = turn.service.store.get_source_view(turn.service.owner, basis['sourceRef'])
    if any(source['sourceIdentity'].get(key) != origin.get(key) for key in source['sourceIdentity']):
        raise AnalysisError('SOURCE_CONNECTION_MISMATCH', '来源引用不属于本次预算工具连接。')
    selection = source['selection']
    if 'resultSetId' in selection:
        from .empty_sources import result
        capture = turn.service.store.get_capture(turn.service.owner, selection['captureRef'])
        receipt, item = result(capture, selection)
        if basis['kind'] == 'FACTS':
            from .query_lineage import fact_draft
            request = fact_draft(request)
        return {**request, 'basis': {'kind': basis['kind'],
            'source': {'executionId': receipt['executionId'], 'resultSetId': item['resultSetId'], 'factIds': []},
            'contextId': receipt['context']['contextId'], 'querySessionId': receipt['querySessionId'],
            **({'memberDimensions': []} if basis['kind'] == 'MEMBERS' else {})}}
    if 'batchId' not in selection:
        raise AnalysisError('SOURCE_DETAIL_REQUIRED', '预算范围查询需要带来源身份的明细结果。')
    from .batch_scope import selected_tables
    from .budget_preparation import _business_fact_reference
    from .adapters.budget_v2 import receipt_from_capture
    capture = turn.service.store.get_capture(turn.service.owner, selection['captureRef'])
    _, table, _, columns, rows = next(selected_tables({selection['captureRef']: capture}, [selection]))
    receipt = receipt_from_capture(capture)
    references = [_business_fact_reference(receipt, selection['stepId'], table, index, column)
                  for index in (range(table['data']['rowCount']) if rows is None else rows) for column in columns]
    if not references or len(references) > 1000:
        raise AnalysisError('SOURCE_FACT_LIMIT', '需要 1 至 1000 个确定事实，未截断来源范围。')
    if len({(ref['executionId'], ref['resultSetId']) for ref in references}) != 1:
        raise AnalysisError('SOURCE_RESULT_SET_CONFLICT', '分别选择实际结果集，不混合不相容的来源。')
    native = {**references[0], 'factIds': sorted({fact for ref in references for fact in ref['factIds']})}
    raw = turn.service.sources.for_capture(capture).raw_receipt(capture['response'])
    dimensions = (member_dimensions(table, columns, receipt, selection.get('grain'))
                  if basis['kind'] == 'MEMBERS' else [])
    if basis['kind'] == 'MEMBERS':
        from .condition_context import previous_target_scopes
        turn.state['memberBasisTargetScopes'] = previous_target_scopes(raw, native, request, capture.get('request'))
    if basis['kind'] == 'FACTS':
        from .query_lineage import fact_draft
        request = fact_draft(request)
    return {**request, 'basis': {'kind': basis['kind'], 'source': native,
                                 'contextId': raw['context']['contextId'], 'querySessionId': raw['querySessionId'],
                                 **({'memberDimensions': dimensions} if basis['kind'] == 'MEMBERS' else {})}}

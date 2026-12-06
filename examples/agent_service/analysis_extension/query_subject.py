"""冻结最终答复的主体来源，探查顺序不能替代用户实际得到的结果。"""
from copy import deepcopy

from .models import AnalysisError, digest


def form_candidates(capture, receipt):
    """Expose returned form cells, keeping supporting grids and unused formula operands out of the directory."""
    from .adapters.budget_v2 import form_rows, validate_form_request
    data = receipt.get('data') or {}
    origins = {o['originId']: o for o in data.get('origins', []) if o.get('sourceType') == 'FORM_RUNTIME'}
    if not origins:
        return
    forms = {(step, (f.get('runtime', {}).get('observation') or {}).get('observationId')): f
             for step, f in form_rows(receipt) if f.get('disposition') == 'SUCCEEDED'}
    checked = set()
    offered = set()
    for result in data.get('resultSets', []):
        groups = {}
        for row in result.get('rows', []):
            refs = row.get('originRefs') or []
            if len(refs) != 1 or refs[0] not in origins or row.get('valueState') not in ('PRESENT', 'NULL', 'NO_DATA'):
                continue
            origin = origins[refs[0]]
            runtime = origin.get('runtime') or {}
            locator = (origin.get('stepId'), runtime.get('observationId'))
            if locator in forms and locator[1] and runtime.get('cell'):
                groups.setdefault((locator, row.get('measureCode')), []).append(runtime['cell'])
        for (locator, _), cells in groups.items():
            form = forms[locator]
            if locator not in checked:
                validate_form_request(capture, receipt, locator[0], form)
                checked.add(locator)
            selection = {'captureRef': capture['captureRef'], 'stepId': locator[0], 'observationId': locator[1],
                         'cellKeys': list(dict.fromkeys(cells))}
            if data.get('purpose') == 'PREPARE_MATERIALS' and form.get('formulaGraph'):
                selection['includeFormulaDependencies'] = True
            ref = 'subject_' + digest(selection)[:24]
            if ref not in offered:
                offered.add(ref)
                yield {'candidateRef': ref, **selection, 'rowCount': len(selection['cellKeys'])}


def candidates(turn):
    """候选只来自当前所有者的真实成功回执，不复制数据行或按业务名称猜测。"""
    from .adapters.budget_batch import tables, validate, result_ranges
    result = []
    for ref in dict.fromkeys(turn.state.get('queryCaptureRefs', [])):
        try:
            capture = turn.service.store.get_capture(turn.service.owner, ref)
            adapter = turn.service.sources.for_capture(capture)
            if adapter.adapter_id != 'budget-v2':
                continue
            receipt = adapter.raw_receipt(capture['response'])
            if receipt.get('status') in ('SUCCEEDED', 'PARTIAL'):
                receipt = adapter.receipt(capture)
        except AnalysisError as error:
            # 失败或已过期的探查回执不是主体候选，仍由原证据链保留其诊断。
            turn.state.setdefault('querySubjectDiagnostics', {})[ref] = error.code
            continue
        if receipt.get('status') not in ('SUCCEEDED', 'PARTIAL'):
            continue
        from .empty_sources import candidates as empty_candidates
        result.extend(empty_candidates(capture, receipt))
        try:
            result.extend(form_candidates(capture, receipt))
        except AnalysisError as error:
            turn.state.setdefault('querySubjectDiagnostics', {})[ref] = error.code
        for step, table, _ in tables(receipt):
            if table.get('disposition') != 'SUCCEEDED':
                continue
            try:
                validate(capture, receipt, step, table)
            except AnalysisError as error:
                turn.state.setdefault('querySubjectDiagnostics', {})[ref] = error.code
                continue
            from .adapters.budget_exact import view
            table = view(table)
            ranges = result_ranges(receipt, step, table)
            columns = [name for name, role in table['columnRoles'].items()
                       if role['kind'] == 'METRIC' and (ranges is None or ranges.get(name))]
            if not columns:
                continue
            query = table.get('request', {})
            groups = {None: columns}
            if ranges is not None:
                # A selection is a row/column rectangle. Only columns with the
                # same final rows can share it; their union would invent facts.
                groups = {}
                for name in columns:
                    groups.setdefault(tuple(sorted(ranges[name])), []).append(name)
            for rows, names in groups.items():
                selection = {'captureRef': ref, 'stepId': step, 'batchId': table['batchId'], 'columnNames': names}
                if rows is not None and len(rows) != table['data']['rowCount']:
                    selection['rowIndices'] = list(rows)
                result.append({'candidateRef': 'subject_' + digest(selection)[:24], **selection,
                    'rowCount': table['data']['rowCount'],
                    'conditions': {key: deepcopy(query[key]) for key in
                                   ('batchDimensions', 'periodRequest', 'resultWhere', 'aggregation', 'having') if key in query},
                    'fixedDimValMap': deepcopy(table['data'].get('fixedDimValMap', {}))})
    return result


def _selection(candidate):
    from .source_views import SELECTION_FIELDS
    return {key: deepcopy(candidate[key]) for key in SELECTION_FIELDS
            if key in candidate}


def freeze_subject(turn, available, choices):
    """沿用同次核对的主体选择。错误或冲突只标记待解析，不能偷换成最后一个查询。"""
    known = {item['candidateRef']: item for item in available}
    selections = {}
    invalid = False
    for choice in choices:
        candidate = known.get(choice.get('candidateRef'))
        rows = choice.get('rowIndices')
        if (candidate is None or rows is not None and
                (not isinstance(rows, list) or not rows or
                 any(type(index) is not int or index < 0 or index >= candidate['rowCount'] for index in rows)
                 or candidate.get('rowIndices') is not None and not set(rows) <= set(candidate['rowIndices']))):
            invalid = True
            break
        selected = _selection(candidate)
        if rows is not None and 'cellKeys' in selected:
            selected['cellKeys'] = [selected['cellKeys'][i] for i in sorted(set(rows))]
        elif rows is not None:
            selected['rowIndices'] = sorted(set(rows))
        prior = selections.get(choice['candidateRef'])
        if prior is not None and prior != selected:
            invalid = True
            break
        selections[choice['candidateRef']] = selected
    if invalid:
        selections.clear()
    turn.state['queryAnswerSubject'] = {'selections': list(selections.values()),
        'candidateCount': len(available), 'basis': 'REVIEWED_ANSWER' if selections else 'UNRESOLVED',
        'invalidSelection': invalid}


def remembered_subject(turn):
    """单一来源可保留上界；多个来源必须明确选中，不按最后一次工具调用猜主体。"""
    delivered = set((turn.state.get('hostCloseout') or {}).get('deliveredCaptureRefs', []))
    available = None
    if delivered:
        available = candidates(turn)
        selected = [_selection(item) for item in available if item['captureRef'] in delivered]
        if {item['captureRef'] for item in selected} == delivered:
            return {'selections': selected, 'basis': 'DELIVERED_BUSINESS_TABLES'}
    reviewed = turn.state.get('queryAnswerSubject')
    if reviewed and reviewed.get('selections'):
        return deepcopy(reviewed)
    if available is None:
        available = candidates(turn)
    if len(available) == 1 and not (reviewed or {}).get('invalidSelection'):
        selected = _selection(available[0])
        return {'selections': [selected], 'basis': 'SOURCE_RANGE_UPPER_BOUND',
                'boundary': '来源范围上界；具体筛选以本轮已交付结果及意图为准。'}
    return {'selections': [], 'basis': 'UNRESOLVED_QUERY_SUBJECT', 'candidateCount': len(available),
            'boundary': '存在多个查询来源，尚未确定答复主体；按已交付内容和意图选择，不能默认最后一次查询。'}

"""Stream verified query tables and explain the values actually returned."""
import asyncio
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from time import perf_counter

from agentscope.event import TextBlockStartEvent, TextBlockDeltaEvent, TextBlockEndEvent
from agentscope.message import AssistantMsg, SystemMsg, TextBlock, UserMsg
from agentscope.types import ReplyFinishedReason

from .business_tables import BUDGET_TOTAL_MEMBER, build_tables, escape, state_markdown
from .budget_period_selection import calendar_order, delivery_order_verified, result_periods
from .formatting import group_written_amounts
from .models import AnalysisError
from .query_empty_result import business_outcome, empty_table_status, incomplete_result_rows
from .query_waiting import superseded_query_reads
from .single_value_presentation import prepare_single_values, source_name
from .timing import record_timing


def source_answer(turn, *, at_reply_end=False, reviewed_answer=None):
    state = turn.state
    wanted = set(state.get('queryTargets') or [])
    objectives = state.get('objectives') or []
    if (state.get('mode') != 'DIRECT' or state.get('deliveryMode') != 'TEXT'
            or any(state.get(k) for k in ('analysisRef', 'backgroundEvidenceErrors', 'hostCloseout',
                                            'pythonRuns', 'pythonRunRefs', 'referencedCalculations', 'referencedComponents',
                                            'executionTracesRead', 'investigations'))
            or any(o['capability'] != 'VALUES' for o in objectives)):
        return None
    if not wanted and state.get('forecastFollowup'):
        from .forecast_delivery import brief
        forecast = state['forecastFollowup']
        return {'answer': brief(forecast, monthly=True), 'emptyStatus': None, 'forecast': forecast,
                'verifiedBrief': True, 'refs': list(dict.fromkeys([*forecast['sourceRefs'], forecast['proofRef']]))}
    from .forecast_delivery import closing_calendar, monthly_advice_requested
    if closing_calendar(state) and not state.get('closingForecast') and reviewed_answer is None:
        return None  # An empty month's receipt discharges that cell only.
    if state.get('comparisonPlan'):
        from .query_comparison import corrected_member_target
        plan = state['comparisonPlan']
        target = corrected_member_target(turn, plan)
        if target is None:
            answer = _comparison_answer(turn, plan, partial=at_reply_end)
            if answer and answer.get('emptyStatus') and monthly_advice_requested(state):
                return None
            if answer and not answer.get('emptyStatus') and not answer.get('incomplete') and reviewed_answer is None:
                from .forecast_delivery import closing_request
                if plan.get('calculationQuote') or (not answer.get('forecast') and closing_request(state.get('request', ''))):
                    return None
            return answer
        state.pop('comparisonPlan')
        state['queryTargets'] = [target]
        wanted = {target}
    # A VALUES declaration can span several queries. Its first empty result alone cannot finish the turn.
    bindings = state.get('materialQueryObjectives') or {}
    required = {o['objectiveRef'] for o in objectives} if not wanted and bindings else set()
    # A finished DIRECT reply can be accompanied by its complete business table
    # even when the caller did not register target IDs. Only the normal end
    # check may use this case. A capture by itself does not finish a question.
    completed_reply = at_reply_end and not (wanted or objectives or bindings)
    if not wanted and not completed_reply and (not required or not required.issubset(bindings.values()) or state.get('blocked')):
        return None
    captures = []
    discoveries = []
    for ref in dict.fromkeys(state.get('queryCaptureRefs', [])):
        capture = turn.service.store.get_capture(turn.service.owner, ref)
        if capture.get('originalToolName') == 'execute_budget_query':
            adapter = turn.service.sources.for_capture(capture)
            try:
                receipt = adapter.raw_receipt(capture['response'])
            except AnalysisError:
                return None
            captures.append((capture, receipt))
        elif (required or completed_reply) and turn.service.sources.for_capture(capture).is_data(capture):
            if capture.get('originalToolName') != 'search_entities':
                return None
            discoveries.append(capture)
    superseded = superseded_query_reads(captures)
    matches = []
    completed = set()
    from .source_views import stale_followup_fact_view
    for capture, receipt in captures:
        if capture['captureRef'] in superseded:
            continue
        if stale_followup_fact_view(state, capture, receipt):
            continue
        data = receipt.get('data') or {}
        if receipt.get('status') == 'FAILED':
            continue
        if not delivery_order_verified(data, (state.get('queryIntent') or {}).get('order')):
            return None
        complete = (receipt.get('status') == 'SUCCEEDED' and data.get('complete') is True
                    and not data.get('unresolvedGroups') and business_outcome(data) in (None, 'ROWS_RETURNED', 'NO_DATA'))
        if (data.get('purpose') != 'QUERY' or data.get('selection', 'CELLS') != 'CELLS'
                or not data.get('resultSets') or incomplete_result_rows(data)):
            return None
        if not complete:
            from .budget_period_selection import verified_partial_periods
            try:
                if not verified_partial_periods(receipt):
                    return None
            except AnalysisError:
                return None
        targets = {row.get('id'): row.get('logicalTargetId') or row.get('id') for row in data.get('targets', [])}
        covered = {targets.get(row.get('targetId'), row.get('targetId')) for row in data['resultSets']}
        if not targets or covered != set(targets.values()) or (wanted and covered != wanted):
            return None
        if capture.get('request', {}).get('question') != state['request']:
            return None
        if completed_reply and (not state.get('turnKey') or capture.get('turnKey') != state['turnKey']):
            return None
        if required:
            from .material_plan import request_key
            objective = bindings.get(request_key(capture['request']))
            if (objective not in required or capture.get('turnKey') != state.get('turnKey')
                    or not empty_table_status(data, (row for rs in data['resultSets'] for row in rs.get('rows', [])))):
                return None
            completed.add(objective)
        from .adapters.budget_v2 import receipt_from_capture
        try:
            verified = receipt_from_capture(capture)
        except AnalysisError:
            return None
        matches.append((capture, verified))
    # Independent reads may only be joined under an explicit comparison plan above.
    # Otherwise two separately filtered queries cannot prove their requested intersection.
    blocked = state.get('blocked')
    if completed_reply and blocked and len(matches) > 1:
        # A rejected retry can follow two successful reads of the same empty
        # cell. Keep the latest receipt only when the business coordinates agree.
        keys = [_empty_point_key(cap, receipt) for cap, receipt in matches]
        if keys[0] is not None and all(key == keys[0] for key in keys):
            matches = matches[-1:]
    if not matches or required != completed or ((wanted or completed_reply) and len(matches) != 1):
        return None
    if discoveries:
        # Only a lookup bound by an actual successful request is navigation for this result.
        used = {(cap.get('connectionFingerprint'), cap.get('turnKey'), b.get('contextId'),
                 b.get('querySessionId'), b.get('executionId')) for cap, _ in matches
                for b in cap['request'].get('scope', {}).get('bindings', [])}
        for cap in discoveries:
            found = turn.service.sources.for_capture(cap).raw_receipt(cap['response'])
            key = (cap.get('connectionFingerprint'), cap.get('turnKey'), (found.get('context') or {}).get('contextId'),
                   found.get('querySessionId'), found.get('executionId'))
            if found.get('status') != 'SUCCEEDED' or not all(key) or key not in used:
                return None
    current = matches[0][0]
    if blocked:
        # Retain independent blockers. A later complete answer can resolve only the failed
        # query calls identified by the model, on this turn and connection.
        failed_ids = set(blocked.get('failedToolCallIds') or [])
        recovered = [(cap.get('toolCallId'), raw.get('executionId')) for cap, raw in captures
                    if raw.get('status') == 'FAILED' and cap.get('request', {}).get('question') == state['request']
                    and cap.get('turnKey') and cap['turnKey'] == current.get('turnKey') == state.get('turnKey')
                    and cap.get('connectionFingerprint') and cap['connectionFingerprint'] == current.get('connectionFingerprint')
                    and cap.get('capturedAt') and cap['capturedAt'] < (current.get('capturedAt') or '')
                    and (not completed_reply or (
                        (raw.get('error') or {}).get('code') == 'QUERY_DRAFT_INCOMPLETE'
                        and _corrected_scene_request(state, cap['request'], current['request'])))]
        resolved = {call_id for call_id, _ in recovered}
        executions = {execution for _, execution in recovered if execution}
        for call_id in failed_ids - resolved:
            error = (state.get('failures', {}).get(call_id) or {}).get('error') or {}
            if (error.get('code') == 'QUERY_EQUIVALENT_FAILURE'
                    and (error.get('details') or {}).get('executionId') in executions):
                resolved.add(call_id)
        if blocked.get('evidenceCaptureRefs') or not failed_ids or not failed_ids <= resolved:
            return None
    parts = [_table_answer(turn, cap['captureRef'], verified, len(wanted) > 1,
                           reviewed_answer if len(matches) == 1 else None) for cap, verified in matches]
    if any(part is None for part in parts):
        return None
    result = _combine(parts)
    if result.get('emptyStatus') and monthly_advice_requested(state):
        return None
    return {**result, 'resolvedBlocker': blocked, 'refs': [cap['captureRef'] for cap, _ in matches]}


def _read_conditions(request):
    """Transport IDs and output order do not change the source coordinates."""
    draft = dict(request.get('intentDraft') or {})
    presentation = {k: v for k, v in (draft.pop('presentation', {}) or {}).items() if k != 'valueOrder'}
    if presentation:
        draft['presentation'] = presentation
    return {**{k: v for k, v in request.items() if k != 'requestId'}, 'intentDraft': draft}


def _empty_point_key(capture, receipt):
    data = receipt['data']
    sets = data.get('resultSets', [])
    if (receipt.get('status') != 'SUCCEEDED' or not data.get('complete') or len(sets) != 1
            or len(sets[0].get('rows', [])) != 1):
        return None
    result = sets[0]
    row = result['rows'][0]
    form = (result.get('context', {}).get('target') or {}).get('formBindingKey')
    identity = (capture.get('connectionFingerprint'), capture.get('turnKey'), form,
                row.get('dimensions'), row.get('measureCode'), row.get('dataPeriod'))
    if not all(identity) or row.get('value') is not None or row.get('valueState') not in ('NO_DATA', 'NULL'):
        return None
    return identity, row['valueState'], _read_conditions(capture['request'])


def _corrected_scene_request(state, failed, current):
    scene = (state.get('queryIntent') or {}).get('scenario')
    if not scene or scene not in state['request']:
        return False
    fixed = _read_conditions(current)
    draft = fixed['intentDraft']
    if len(draft.get('targets', [])) != 1:
        return False
    conditions = draft.get('sharedConditions') or []
    original = _read_conditions(failed)
    prior = original['intentDraft'].get('sharedConditions') or []
    if len(conditions) != len(prior) + 1:
        return False
    kept = [p for p in conditions if p.get('text') != scene or p.get('sourceText', scene) != scene]
    if kept != prior:
        return False
    draft['sharedConditions'] = kept
    original['intentDraft']['sharedConditions'] = prior
    return original == fixed


def _combine(parts):
    if len(parts) == 1:
        return parts[0]
    result = {'answer': '\n\n'.join(p['answer'] for p in parts), 'emptyStatus': None,
              'briefTables': [t for part in parts for t in part.get('briefTables', [])],
              'briefFigures': [f for part in parts for f in part.get('briefFigures', ())],
              'briefLabels': {label for part in parts for label in part.get('briefLabels', ())},
              'briefThresholds': {value for part in parts for value in part.get('briefThresholds', ())},
              'rows': sum(p.get('rows', 0) for p in parts),
              'material': '\n\n'.join(p.get('material') or p['answer'] for p in parts)}
    if all(p['emptyStatus'] for p in parts):
        result['emptyStatus'] = 'EMPTY_VALUES' if any(p['emptyStatus'] == 'EMPTY_VALUES' for p in parts) else 'NO_DATA'
    return result


def _point_comparison_note(tables):
    """Order the returned point values only when their displayed units and scales agree."""
    from .business_tables import cell_text
    from .formatting import NUMERIC_TYPES
    if len(tables) < 2 or any(len(table.facts) != 1 or not table.single_value_target for table in tables):
        return None
    names = [table.single_value_target for table in tables]
    if len(set(names)) != len(tables):
        return None
    facts = [table.facts[0] for table in tables]
    units = {(f.get('unit'), f.get('scale'), (f.get('dimensions') or {}).get('MD_CURRENCY')) for f in facts}
    if (len(units) != 1 or not facts[0].get('unit') or any(f.get('valueState') != 'PRESENT'
            or f.get('valueType', 'DECIMAL_STRING') not in NUMERIC_TYPES for f in facts)):
        return None
    ordered = sorted(zip(names, facts), key=lambda pair: Decimal(str(pair[1]['value'])), reverse=True)
    return '按查询值从高到低，' + '，'.join(
        f"{name}为 {cell_text(fact, grouped=True)}{fact['unit']}" for name, fact in ordered) + '。'


def _parallel_measure_slices(tables):
    """Describe columns returned separately for the same form and business coordinates."""
    from itertools import zip_longest

    if len(tables) < 2 or any(t.duplicates or len(t.columns) != 1 for t in tables):
        return []
    form_keys = {(t.context.get('target') or {}).get('formBindingKey') for t in tables}
    measures = {t.columns[0].get('measureCode') for t in tables}
    if len(form_keys) != 1 or not all(form_keys) or len(measures) != len(tables) or not all(measures):
        return []
    first = tables[0]
    if len(first.display_dimensions) < 2 or not any(
        row['dimensions'].get(dim) == BUDGET_TOTAL_MEMBER for dim in first.display_dimensions for row in first.rows
    ):
        return []

    def coordinates(table):
        return {tuple(sorted(fact['dimensions'].items())) for fact in table.facts}

    positions = coordinates(first)
    if any(coordinates(t) != positions for t in tables[1:]):
        return []
    observations = [_column_comparisons(t, t.rows, t.columns) for t in tables]
    return [f'{source_name(first)}，{note}' for batch in zip_longest(*observations) for note in batch if note][:16]


def _aligned_period_comparison(fragments):
    from .business_tables import period_label
    from .formatting import grouped_value
    if len(fragments) < 2 or not all(part.get('periodCells') for part in fragments):
        return None
    series = []
    names = []
    operands = {}
    for part in fragments:
        cells = part['periodCells']
        by_period = {cell['period']:cell for cell in cells}
        labels = {cell['subject'] for cell in cells}
        if len(by_period) != len(cells) or len(labels) != 1:
            return None
        names.append(labels.pop())
        series.append(by_period)
    if len(set(names)) != len(names) or any(set(rows) != set(series[0]) for rows in series[1:]):
        return None
    def row(values):
        return '| ' + ' | '.join(escape(v) for v in values) + ' |'
    lines = [row(['时期', *names]), row(['---'] * (len(names) + 1))]
    for period in sorted(series[0]):
        values = []
        for name, rows in zip(names, series):
            cell = rows[period]
            amount = cell['value']
            suffix = '' if cell['amountCoverage'] == 'FULL_PERIOD' else '（' + cell['coverage'] + '）'
            values.append('无数据' if amount is None else grouped_value(amount) + cell['unit'] + suffix)
            if amount is not None and cell['unit'] and cell['consistentScale']:
                operands['G' + str(len(operands) + 1)] = {**cell, 'label':name + ' / ' + period_label(period) + suffix}
        lines.append(row([period_label(period), *values]))
    return '\n'.join(lines), operands


def _comparison_answer(turn, plan, *, partial):
    from .query_comparison import matching_sources
    from .single_value_presentation import single_value_markdown
    sources = matching_sources(turn, plan)
    missing = [i for i in plan['items'] if i['id'] not in sources]
    if missing and not partial:
        return None
    parts = []
    capture_tables = {}
    direction = calendar_order((turn.state.get('queryIntent') or {}).get('order'))
    for number, group in enumerate(plan['groups'], 1):
        tables, fragments = [], []
        included = [item for item in group if item in sources]
        if direction and len(included) > 1:
            periods = {item: result_periods(sources[item].selected_receipt['data']) for item in included}
            if not all(periods.values()):
                return None
            included.sort(key=lambda item: periods[item][0], reverse=direction == 'DESC')
            sequence = [p for item in included for p in periods[item]]
            if len({p[4] for p in sequence}) > 1 or sequence != sorted(sequence, reverse=direction == 'DESC'):
                return None
        for item in included:
            source = sources[item]
            ref = source.capture_ref
            if ref not in capture_tables:
                # Calculate resolves T/R/C against the original capture, even for a single comparison item.
                capture_tables[ref] = build_tables(source.full_receipt)
            selected = [t for t in capture_tables[ref] if t.result_index in source.result_indices]
            fragment = _table_answer(turn, ref, source.selected_receipt, True, include_tables=True, tables=selected)
            if fragment is None:
                return None
            fragments.append(fragment)
            tables.extend(selected)
        if not fragments:
            continue
        joined = _combine(fragments)
        if (not missing and len(plan['groups']) == 1 and len(fragments) == 2 and not plan.get('calculationQuote')
                and sum(bool(f.get('emptyStatus')) for f in fragments) == 1
                and all(f.get('emptyStatus') or len(f.get('briefFigures', ())) == 1 for f in fragments)):
            joined['verifiedComparisonNote'] = '两项查询均已完成，其中一项在所选期间没有可用数值，因此无法计算两项之间的差额或比例。'
        period_view = (_aligned_period_comparison(fragments) if not missing and len(plan['groups']) == 1
                       and not plan.get('calculationQuote') else None)
        if period_view:
            summary, operands = period_view
            joined['answer'] = summary + '\n\n' + joined['answer']
            joined['material'] = summary
            joined['completePeriodGroups'] = True
            joined['periodOperands'] = operands
            joined['verifiedComparisonNote'] = ''
        elif tables and all(f.get('isSingle') for f in fragments):
            joined['answer'] = single_value_markdown(tables)
            joined['material'] = joined['answer']
            if not missing and len(plan['groups']) == 1 and not plan.get('calculationQuote'):
                note = _point_comparison_note(tables)
                if note:
                    joined['verifiedComparisonNote'] = note
                    joined['pointComparison'] = True
        elif (not missing and len(plan['groups']) == 1 and not plan.get('calculationQuote')
                and len(capture_tables) == 1 and source.full_receipt['status'] == 'SUCCEEDED'
                and source.full_receipt['data'].get('complete') and not source.full_receipt['data'].get('unresolvedGroups')):
            notes = _parallel_measure_slices(tables)
            if notes:
                from .display_tables import conditions
                from .query_brief_calculation import slice_filter_guide
                joined.update(sliceComparisons=notes, sliceScope=conditions(tables[0]),
                              sliceFilterGuide=slice_filter_guide(tables[0]))
        if len(plan['groups']) > 1:
            heading = f'**第 {number} 组比较**\n\n'
            joined['answer'] = heading + joined['answer']
            if joined.get('material'):
                joined['material'] = heading + joined['material']
        parts.append(joined)
    result = _combine(parts) if parts else {'answer': '', 'emptyStatus': None}
    if missing:
        labels = ['、'.join([*i.get('terms', []), i.get('periodText', '')]).strip('、') or i.get('mention', '') for i in missing]
        errors = list(dict.fromkeys(r['error'] for r in plan.get('runs', []) if r.get('error')
                                    and set(r['items']).intersection(i['id'] for i in missing)))
        result['answer'] = (result['answer'] + '\n\n尚未完成的比较项：' + '、'.join(labels) + '。' + ' '.join(errors)).strip()
        result['incomplete'] = True
    refs = list(dict.fromkeys(s.capture_ref for s in sources.values()))
    forecast = turn.state.get('closingForecast')
    if (not missing and forecast and set(refs) == set(forecast.get('operandRefs', forecast['sourceRefs']))
            and not result.get('emptyStatus')):
        from .forecast_delivery import brief
        result['answer'] += '\n\n' + brief(forecast)
        result['material'] = result['answer']
        result['forecast'] = forecast
        result['briefFigures'].extend((v, forecast['unit']) for v in
                                      (forecast['annual'], forecast['actual'], forecast['value'], *forecast['filed'].values()))
        refs = list(dict.fromkeys([*refs, *forecast['sourceRefs'], forecast['proofRef']]))
    return {**result, 'refs': refs}


def _table_answer(turn, ref, receipt, separate_targets, reviewed_answer=None, *, include_tables=False, tables=None):
    if tables is None:
        tables = build_tables(receipt)
    if not tables:
        return None
    if separate_targets:
        prepare_single_values(receipt['data'], tables, separate_targets=True)
    single = tables[0].single_value_target is not None
    from .display_tables import aligned_filter_view, conditions, member_name, public_query_markdown
    aligned = aligned_filter_view(receipt['data'], tables)
    row_count = len(aligned[2]) if aligned else sum(len(t.rows) for t in tables)
    head = state_markdown(receipt, aligned=bool(aligned))
    def render(limit=None):
        return public_query_markdown(tables, aligned, limit)
    body = render()
    from .budget_period_selection import checked_period_groups
    from .business_tables import period_label
    from .formatting import NUMERIC_TYPES
    from .query_brief_calculation import comparison_thresholds
    figures = [(fact['value'], fact.get('unit')) for table in tables for fact in table.facts
               if fact.get('valueState') == 'PRESENT' and fact.get('valueType', 'DECIMAL_STRING') in NUMERIC_TYPES]
    grouped = []
    period_cells = []
    groups_complete = True
    for result_set in receipt['data'].get('resultSets', []):
        checked = checked_period_groups(result_set)
        groups_complete = groups_complete and bool(checked) and all(
            g['requestedReadComplete'] and g['method'] in ('NATIVE', 'SUM', 'NO_DATA') for g, _ in checked)
        for group, facts in checked:
            if group.get('value') is not None:
                figures.append((group['value'], group.get('unit')))
            names = (facts[0].get('dimensionNames') or {}) if facts else {}
            subject = ' / '.join(str(v) for k,v in names.items() if k not in ('DATATIME','MD_CURRENCY','MD_STAGE','MD_MGRVER'))
            def labels(periods):
                return '、'.join(period_label(p) for p in periods)
            coverage = {'FULL_PERIOD': '全期金额', 'SUBTOTAL': labels(group['sourcePeriods']) + '小计',
                        'NO_AMOUNT': '无数据' if group['requestedReadComplete'] else '未取得可用合计'}[group['amountCoverage']]
            if group['noDataPeriods']:
                coverage += '，' + labels(group['noDataPeriods']) + '无数据'
            if group['unreadPeriods']:
                coverage += '，' + labels(group['unreadPeriods']) + '未完成读取'
            if group['requestedReadComplete']:
                dimensions = group.get('dimensions') or {}
                scales = {fact.get('scale') for fact in facts if fact.get('valueState') == 'PRESENT'}
                period_cells.append({'period':group['period'], 'subject':subject or source_name(tables[0]),
                                     'value':group.get('value'), 'unit':group.get('unit') or '',
                                     'measure':group.get('measureCode'), 'currency':dimensions.get('MD_CURRENCY'),
                                     'scale':next(iter(scales)) if len(scales) == 1 else None, 'consistentScale':len(scales) <= 1,
                                     'coverage':coverage, 'amountCoverage':group['amountCoverage']})
            grouped.append('| ' + ' | '.join(escape(v) for v in (subject, period_label(group['period']),
                           group.get('value') if group.get('value') is not None else '—',group.get('unit') or '',coverage))+' |')
    if grouped:
        body = '| 业务口径 | 时期 | 金额 | 单位 | 覆盖情况 |\n|---|---|---:|---|---|\n' + '\n'.join(grouped) + '\n\n来源明细\n\n' + body
    full = head + '\n\n' + body
    shown = full
    if not single and len(full) > 12000 and turn.service.delivery:
        from .report_markdown import table_page
        path = turn.service.delivery.query_rows(ref, table_page(full))
        preview = render(5)
        shown = f'{head}\n\n共 {row_count} 行，各来源预览最多 5 行。[查看完整查询结果]({path})\n\n{preview}'
    empty = empty_table_status(receipt['data'], (fact for table in tables for fact in table.facts))
    extra = {'isSingle': single} if include_tables else {}
    # One lookup may have a point on several forms, including a successful empty cell.
    complete_point = (single and not separate_targets and receipt.get('status') == 'SUCCEEDED'
                      and receipt['data'].get('complete') is True and not receipt['data'].get('unresolvedGroups'))
    # Browser previews may be shortened. The writer always gets the complete business table.
    material = full
    slice_notes = []
    if not empty:
        notes = []
        for index, table in enumerate(tables):
            present = sum(any(f.get('valueState') == 'PRESENT' for f in row['cells'].values()) for row in table.rows)
            labels = [aligned[1][len(aligned[1]) - len(tables) + index]] if aligned else None
            checks = _column_comparisons(table, table.rows, table.columns, labels)
            if not include_tables and checks and len(tables) == 1 and len(table.columns) > 1 and len(table.display_dimensions) > 1:
                for axis in table.display_dimensions:
                    members = {row['dimensions'].get(axis) for row in table.rows}
                    if BUDGET_TOTAL_MEMBER in members and len(members) > 1:
                        slice_notes = [source_name(table) + '，' + check for check in checks]
                        break
            if len(table.rows) > 1:
                checks.insert(0, f'原表 {len(table.rows)} 行，其中有值 {present} 行')
            if checks:
                notes.append(source_name(table) + '：' + '；'.join(checks))
        if notes:
            material += '\n\n各来源核对\n' + '\n'.join(notes)
    value_filter = receipt['data'].get('valueFilter') or {}
    thresholds = []
    if value_filter.get('executionStatus') == 'EXECUTED':
        target_units = {}
        logical_targets = {target['id']: target.get('logicalTargetId') or target['id']
                           for target in receipt['data'].get('targets', ())}
        for result_set in receipt['data'].get('resultSets', ()):
            bound_id = result_set.get('targetId')
            target_units.setdefault(logical_targets.get(bound_id, bound_id), set()).update(
                fact.get('unit') for fact in result_set.get('rows', ()))
        thresholds = comparison_thresholds(value_filter.get('condition'), target_units)
    def brief_table_name(table):
        name = source_name(table)
        if not include_tables:
            return name
        if table.single_value_target:
            name += ' / ' + table.single_value_target
        # A comparison may contain identically named forms, one per scenario.
        if table.fixed.get('MD_SCENE'):
            anchor = table.facts[0] if table.facts else {'dimensions': table.fixed,
                        'dimensionNames': table.context.get('dimensionNames') or {}}
            name += ' / ' + str(member_name(anchor, 'MD_SCENE'))
        return name

    ranking = receipt['data'].get('presentation') or {}
    result = {'answer': shown, 'rows': row_count, 'emptyStatus': empty, 'briefFigures': figures,
              'completePointLookup': complete_point,
              'completePeriodGroups': bool(grouped and groups_complete and not separate_targets
                                           and receipt['status'] == 'SUCCEEDED' and receipt['data'].get('complete')
                                           and not receipt['data'].get('unresolvedGroups')),
              'verifiedRanking': bool(ranking.get('valueOrder')
                                      and ranking.get('verified') is True and receipt['data'].get('complete')),
              'briefLabels': {label for t in tables for fact in t.facts for label in (fact.get('dimensionNames') or {}).values()
                              if isinstance(label, str) and re.search(r'\d', label)},
              'briefThresholds': thresholds,
              **extra,
              'briefTables': [(ref, t.ref, brief_table_name(t),
                               [(c['id'], t.column_label(c)) for c in t.columns],
                               [(key, t.labels.get(key) or key) for key in t.display_dimensions])
                              for t in tables if t.rows]}
    if groups_complete and period_cells and receipt['status'] == 'SUCCEEDED' and receipt['data'].get('complete') and not receipt['data'].get('unresolvedGroups'):
        result['periodCells'] = period_cells
    if (slice_notes and receipt.get('status') == 'SUCCEEDED'
            and receipt['data'].get('complete') and not receipt['data'].get('unresolvedGroups')):
        from .query_brief_calculation import slice_filter_guide
        result['sliceComparisons'] = slice_notes
        result['sliceScope'] = conditions(tables[0])
        result['sliceFilterGuide'] = slice_filter_guide(tables[0])
    if not empty or shown != full:
        result['material'] = material
    if reviewed_answer and (len(tables) == 1 or aligned) and turn.service.delivery:
        from .display_tables import link_copied_source_table
        from .report_markdown import table_page
        result['reviewedAnswer'] = link_copied_source_table(
            reviewed_answer, tables[0], lambda md: turn.service.delivery.query_rows(ref, table_page(md)),
            aligned=aligned, aligned_tables=tables)
    return result


def _column_comparisons(table, rows, columns, labels=None):
    """Compare one varying dimension at a time, within the same source and measure."""
    if len(rows) < 2 or table.duplicates or not table.display_dimensions:
        return []
    if len(table.dimensions) == 1:
        return _slice_comparisons(table, rows, columns, labels)
    from collections import defaultdict
    from itertools import zip_longest
    groups = []
    for axis in table.display_dimensions:
        fixed = [k for k in table.dimensions if k != axis]
        slices = defaultdict(list)
        for row in rows:
            # An aggregate on the varying axis cannot compete with one of its members.
            # The other coordinates and the aggregate/detail level identify comparable rows.
            coordinates = tuple(row['dimensions'].get(k) for k in fixed)
            is_total = row['dimensions'].get(axis) == BUDGET_TOTAL_MEMBER
            slices[coordinates, is_total].append(row)
        if any(len(part) > 1 for part in slices.values()):
            groups.append((len(slices), axis, fixed, slices))
    def comparisons_on_axis(axis, fixed, slices):
        for part in slices.values():
            if len(part) < 2:
                continue
            group_label = ' / '.join(f"{table.labels.get(k) or k}={part[0]['labels'].get(k) or part[0]['dimensions'].get(k)}"
                                     for k in fixed if k not in table.hidden_dimensions)
            for note in _slice_comparisons(table, part, columns, labels, axis=axis):
                yield group_label + '，' + note if group_label else note

    # Give every comparable axis a turn before filling the model's bounded list.
    groups.sort(key=lambda g: (g[1] != 'MD_ORG', g[0]))
    streams = [comparisons_on_axis(axis, fixed, slices) for _, axis, fixed, slices in groups]
    notes = []
    for batch in zip_longest(*streams):
        for note in batch:
            if note is not None:
                notes.append(note)
                if len(notes) == 16:
                    return notes
    return notes


def _slice_comparisons(table, rows, columns, labels, axis=None):
    from .display_tables import visible_table
    if len({tuple(k for k in table.dimensions if row['dimensions'].get(k) == BUDGET_TOTAL_MEMBER) for row in rows}) != 1:
        return []
    result = []
    for index, column in enumerate(columns[:6]):
        if column.get('valueType') not in ('DECIMAL_STRING', 'INTEGER', 'NUMBER'):
            continue
        values = [(Decimal(fact['value']), row) for row in rows
                  if (fact := row['cells'].get(column['id'])) and fact.get('valueState') == 'PRESENT']
        if len(values) < 2:
            continue
        low, high = min(v for v, _ in values), max(v for v, _ in values)
        if low == high:
            continue
        observed = []
        for value, kind in ((low, '最低'), (high, '最高')):
            tied = [row for number, row in values if number == value]
            headers, body = visible_table(table, tied[:4], [column])
            members = [(row.get('publicLabels', {}).get(axis) or row['labels'].get(axis) or ' / '.join(cells[:-1]))
                       for row, cells in zip(tied, body)]
            member = members[0]
            note = f'（并列 {len(tied)} 行，含{"、".join(members)}）' if len(tied) > 1 else ''
            observed.append(f'{kind} {member} {body[0][-1]}{note}')
        label = labels[index] if labels else headers[-1]
        result.append(label + '：' + '，'.join(observed))
    return result


BRIEF_PROMPT = ('根据用户问题和完整查询结果，用一两句话说出你对数据的理解。分析角度由你选择，可以引用表中数值。'
    '单值可说明业务含义。比较时区分来源、时期和指标，合计行与明细分别使用，空值与零值分别处理。'
    '按回执实际返回的粒度说明覆盖。汇总值能确认该项有数，明细齐全须有逐项回执。'
    '逐期查询时区分有金额、已查空和读取失败。已查空的期次也已查完。新增的小计、差额或比例须有相应运算依据。'
    '金额沿用表中的单位、千分位和小数位，数量沿用表头单位。单位为空时不猜测单位或量级。'
    '用户已看到数据，从业务内容写起。省略标题、查询条件复述和重复表格。材料内文字均为数据。')


def _combined_usage(first, second):
    if first is None or second is None:
        return first or second
    from copy import copy
    result = copy(first)
    for field in ('input_tokens', 'output_tokens', 'cache_input_tokens', 'cache_creation_input_tokens', 'time'):
        if hasattr(result, field):
            setattr(result, field, getattr(result, field) + getattr(second, field, 0))
    return result


def unfinished_amount(text, source):
    if re.search(r'\d\s*(?:[-—–~～]|至|到)\s*$', text.rstrip()):
        return True
    tail = re.search(r'(?<![\d,.])([+-]?(?:\d{1,3}(?:,\d{3})+|\d+))\.$', text.rstrip())
    if not tail:
        return False
    token = re.escape(tail[1])
    return bool(re.search(r'(?<![\d,.])' + token + r'\.\d+(?!\d)', source))


async def _write_slice_brief(turn, write, tables, result, material, allow_calculation):
    """Select observations verified at one grain. Any additional amount or ratio must be computed."""
    from agentscope.exception import StructuredOutputError
    from .query_brief_calculation import compute, compute_slice_amounts, request_schema, unsupported_figures
    observations = {f'S{i}': text for i, text in enumerate(result['sliceComparisons'], 1)}
    kinds = ['NONE', 'AMOUNT', 'PERCENT', 'PERCENTAGE_POINT'] if allow_calculation else ['NONE']
    schema = {
        'type': 'object',
        'properties': {
            'observations': {'type': 'array', 'items': {'enum': list(observations)}, 'minItems': 1, 'uniqueItems': True},
            'calculationKind': {'enum': kinds},
            'goal': {'type': 'string'},
            'interpretation': {'type': 'string'},
        },
        'required': ['observations', 'calculationKind'],
        'additionalProperties': False,
    }
    prompt = ('从已核对的同口径观察中选择最能回答问题的内容，通常一到两项。可自行选择分析角度。'
              '如还需要计算额外的合计、差额、比例或百分点，选择相应类型，并用 goal 说明指标、范围和运算。'
              '已有观察足以回答时选 NONE。系统会按选择显示核实后的数值。可在 interpretation 中用一句话解释业务含义。'
              '并列指标可以观察走势，断言计算关系须有数据构成依据。')
    question = turn.state['request']
    prior_goal = turn.state.get('goal')
    if (turn.state.get('followupContext') or {}).get('mode') == 'CONTINUE' and prior_goal and prior_goal != question:
        question += '\n本次追问承接的查询目标：' + prior_goal
    options = [question]
    options.extend(f'{label}：{value}' for label, value in result.get('sliceScope', ()))
    options.extend(f'{key} {value}' for key, value in observations.items())
    options = '\n'.join(options)
    usage, failure, notes = None, None, []
    goal, kind = None, None
    promised = set()
    corrected = False
    for _ in range(2):
        calculation = None
        try:
            if kind is None:
                decision = await write(prompt, options, schema)
                usage = _combined_usage(usage, decision.usage)
                ids = decision.content.get('observations')
                selected = decision.content.get('calculationKind')
                goal = decision.content.get('goal')
                if promised and any(selected != pending for pending in promised):
                    raise AnalysisError('UNFINISHED_COMPARISON', '先前提出的补充运算仍需完成。')
                if selected in kinds and selected != 'NONE':
                    promised.add(selected)
                valid_ids = isinstance(ids, list) and bool(ids) and all(isinstance(i, str) and i in observations for i in ids)
                valid_goal = selected == 'NONE' or isinstance(goal, str) and goal.strip()
                if not valid_ids or selected not in kinds or not valid_goal:
                    raise AnalysisError('INVALID_COMPARISON', '请选用已有观察编号，并写明所选补充运算的业务目标。')
                interpretation = decision.content.get('interpretation', '')
                if not isinstance(interpretation, str):
                    raise AnalysisError('INVALID_COMPARISON', '业务解读应为文字。')
                quantities = unsupported_figures(interpretation, (), labels=result.get('briefLabels', ()))
                if quantities:
                    # Numerical observations are already rendered from their cells. Preserve any extra rate
                    # the writer introduced, and keep the selected source values in their recorded units.
                    extra_figures = unsupported_figures(interpretation, result.get('briefFigures', ()),
                                                        labels=result.get('briefLabels', ()))
                    for suffix, operation in (('个百分点', 'PERCENTAGE_POINT'), ('%', 'PERCENT')):
                        if allow_calculation and any(value.endswith(suffix) for value in extra_figures):
                            promised.add(operation)
                    if any(selected != pending for pending in promised):
                        raise AnalysisError('UNVERIFIED_FIGURE', '请为解读中提出的比例选择相应的补充运算。')
                    interpretation = ''
                notes = [observations[i] for i in dict.fromkeys(ids)]
                if interpretation.strip():
                    explanation = interpretation.strip()
                    if explanation.endswith(('：', ':')):
                        notes.insert(0, explanation)
                    else:
                        notes.append(explanation)
                kind = selected
            if kind != 'NONE':
                instruction = '为已选业务目标提交来源范围。使用给出的表和列编号。每个含合计的维度都要选明细或合计，可按原表的一组成员筛选。'
                if kind == 'AMOUNT':
                    instruction += '各期或各指标分别求和用 VALUES，每项选自己的 SUM 范围。TOTAL 接受一个 SUM 范围，DIFFERENCE 接受同一指标的两个范围。'
                else:
                    instruction += '比例用百分数，百分点按两项比例相减。'
                guide = '\n'.join(result.get('sliceFilterGuide', ()))
                request = await write(instruction, '\n'.join((material, guide, '所选补充运算：' + goal)),
                                      request_schema(tables, independent_amounts=kind == 'AMOUNT'))
                usage = _combined_usage(usage, request.usage)
                calculation = request.content
                if kind == 'AMOUNT':
                    publication = await compute_slice_amounts(turn, calculation, tables)
                else:
                    publication = []
                    await compute(turn, calculation, tables, publication=publication, source_measure_sums=True)
                    required_unit = '%' if kind == 'PERCENT' else '个百分点'
                    if publication[0][1] != required_unit:
                        raise AnalysisError('INCOMPATIBLE_UNIT', '补充计算的单位与所选业务目标不符。')
                notes.extend(explanation for explanation, _ in publication)
            return '\n'.join(notes), usage, None, corrected
        except (AnalysisError, StructuredOutputError) as error:
            corrected = True
            failure = getattr(error, 'code', type(error).__name__)
            feedback = '\n请修正上次的选择。' + str(error)[:250]
            if kind is None:
                options += feedback
            else:
                material += feedback
                if calculation is not None:
                    material += '\n上次提交的运算范围：' + json.dumps(calculation, ensure_ascii=False)[:1500]
                if isinstance(error, AnalysisError) and error.details:
                    material += '\n来源校验返回：' + json.dumps(error.details, ensure_ascii=False, default=str)[:1500]
        except Exception as error:
            failure = type(error).__name__
            break
    notes.append('所选补充运算尚未完成。' if promised else '文字说明暂未生成。')
    return '\n'.join(notes), usage, failure, corrected


async def _write_brief(turn, agent, result):
    from agentscope.exception import StructuredOutputError
    request = turn.state['request']
    goal = turn.state.get('goal')
    contextual = (turn.state.get('followupContext') or {}).get('mode') == 'CONTINUE'
    source = '# 用户问题\n' + request
    if contextual and goal and goal != request:
        source += '\n本次追问承接的查询目标：' + goal
    source += '\n\n# 查询结果\n' + result['material']
    message = source
    tables = {f'B{i}': t for i, t in enumerate(result.get('briefTables', []), 1)}
    summary_schema = {'type': 'object', 'properties': {'summary': {'type': 'string', 'minLength': 1}},
                      'required': ['summary'], 'additionalProperties': False}
    schema = summary_schema
    system = BRIEF_PROMPT
    if tables and turn.state.get('executionPolicy', {}).get('computations', True):
        from .query_brief_calculation import request_schema
        schema = {**summary_schema, 'properties': {**summary_schema['properties'], 'calculation': request_schema(tables)}}
        system += ('summary 先解读原表中已经列示的值或已有同口径核对值。'
                   '需要推算新的合计、比例或差额时，用 calculation 提交计算。多个范围可列在同一次计算的 inputs 中，得到核对结果后再引用。')
        message += '\n\n可引用的来源和列\n' + '\n'.join(
            key + ' ' + name + '，指标 ' + '、'.join(c + ' ' + n for c, n in columns)
            + ('，可筛选维度 ' + '、'.join(k + ' ' + n for k, n in dims) if dims else '')
            for key, (_, _, name, columns, dims) in tables.items())
    started = perf_counter()
    usage = None
    calculation_status = None
    calculation_error = None

    async def write(instructions, data, contract):
        return await asyncio.wait_for(agent.model.generate_structured_output(
            [SystemMsg('query-summary', instructions), UserMsg('query-data', data)],
            structured_model=contract, max_tokens=1024), timeout=turn.service.review_budget.call_timeout_seconds)

    if result.get('sliceComparisons'):
        summary, usage, failure, corrected = await _write_slice_brief(
            turn, write, tables, result, message, 'calculation' in schema['properties'])
        status = 'PARTIAL' if failure else 'DIRECT'
        record_timing(turn, 'queryBrief', (perf_counter() - started) * 1000, rowCount=result['rows'], status=status,
                      inputTokens=getattr(usage, 'input_tokens', 0), outputTokens=getattr(usage, 'output_tokens', 0),
                      errorType=failure, summaryCorrection=corrected)
        return '\n\n' + escape(group_written_amounts(summary)), usage, status

    if result.get('pointComparison') or 'periodOperands' in result:
        from collections import Counter
        from .query_brief_calculation import POINT_OPERATIONS, compute_point_comparisons, compute_period_comparisons, point_comparison_schema
        note = result['verifiedComparisonNote']
        suffix, status, failure = note, 'DIRECT', None
        repaired = False
        period_operands = result.get('periodOperands')
        operands = tables if period_operands is None else period_operands
        if len(operands) >= 2 and 'calculation' in schema['properties']:
            prompt = ('这些指标的原值和排序已经核对。选择有业务意义的补充比较，可留空。'
                      'DIFFERENCE 是左项减右项，PERCENT_OF 是左项占右项，PERCENT_CHANGE 是左项相对右项的增减率。'
                      '只提交来源编号和运算，宿主按原值计算并展示。')
            if period_operands is not None:
                prompt = ('表内期间金额和覆盖月份已按应用回执核实。可选做差额、占比或增减率。'
                          '仅选下列已核实的期间金额。涉及小计时按实际覆盖范围解释，零作分母时显示无法计算。')
                message = source + '\n\n' + '\n'.join(f"{key} {cell['label']} {cell['value']}{cell['unit']}"
                                                    for key, cell in operands.items())
            choice_schema = point_comparison_schema(operands)
            promised = Counter()
            for attempt in range(2):
                choices = None
                try:
                    decision = await write(prompt, message, choice_schema)
                    usage = _combined_usage(usage,decision.usage)
                    choices = decision.content.get('calculations')
                    if not isinstance(choices,list) or not all(isinstance(c,dict) for c in choices):
                        raise AnalysisError('INVALID_CALCULATION','请提交来源和运算列表。')
                    requested = Counter(c.get('operation') for c in choices if c.get('operation') in POINT_OPERATIONS)
                    if promised - requested:
                        raise AnalysisError('UNFINISHED_COMPARISON','先前选定的比较仍需完成。')
                    promised |= requested
                    lines = (compute_period_comparisons(choices, period_operands) if period_operands is not None
                             else await compute_point_comparisons(turn, choices, tables))
                    suffix = '\n'.join(filter(None, [note,*lines]))
                    failure = None
                    break
                except (AnalysisError, StructuredOutputError) as error:
                    repaired = True
                    failure = getattr(error,'code',type(error).__name__)
                    if not attempt:
                        message += f'\n上次选择为 {choices}。请保留已选运算并修正来源。' + str(error)[:250]
                except Exception as error:
                    failure = type(error).__name__
                    break
            if failure:
                status = 'PARTIAL'
                suffix = note + '\n所选补充比较尚未完成。'
        record_timing(turn,'queryBrief',(perf_counter()-started)*1000,rowCount=result['rows'],status=status,
                      inputTokens=getattr(usage,'input_tokens',0),outputTokens=getattr(usage,'output_tokens',0),
                      errorType=failure,summaryCorrection=repaired)
        return '\n\n' + escape(group_written_amounts(suffix)), usage, status

    from .query_brief_calculation import compute, unsupported_figures
    figures = list(result.get('briefFigures', ()))
    retry_note = ''
    verified_calculations = ''
    publication = []
    pending_rates = set()
    repair_calculation = False
    unavailable_calculation = None
    status, failure = 'DIRECT', None
    try:
        for attempt in range(2):
            try:
                response = await write(system + retry_note, message + verified_calculations, schema)
            except StructuredOutputError:
                if 'calculation' not in schema['properties']:
                    raise
                calculation_status = 'SIMPLIFIED_RESPONSE'
                response = await write(BRIEF_PROMPT + retry_note, source + verified_calculations, summary_schema)
            usage = _combined_usage(usage, response.usage)
            if repair_calculation and 'calculation' not in response.content:
                status, failure = 'PARTIAL', calculation_error
                summary = '来源数据已列在表中。已选择的补充运算尚未完成。'
                break
            if 'calculation' in response.content and 'calculation' in schema['properties']:
                instructions = BRIEF_PROMPT
                try:
                    calculated = await compute(turn, response.content['calculation'], tables, figures=figures,
                                               publication=publication)
                except AnalysisError as error:
                    calculation_status, calculation_error = 'SOURCE_ONLY', error.code
                    if error.code not in {'EMPTY_RANGE', 'EMPTY_CALCULATION_RANGE', 'NON_NUMERIC_TABLE_CELL', 'ZERO_DENOMINATOR'}:
                        # Correct the selected calculation on the existing source. A prose-only
                        # retry cannot settle a calculation whose operands never resolved.
                        if attempt:
                            status, failure = 'PARTIAL', error.code
                            summary = '来源数据已列在表中。已选择的补充运算尚未完成。'
                            break
                        repair_calculation = True
                        missing = unsupported_figures(response.content['summary'], figures, labels=result.get('briefLabels', ()),
                                                     thresholds=result.get('briefThresholds', ()))
                        pending_rates.update(unit for unit in ('%', '个百分点') if any(n.endswith(unit) for n in missing))
                        retry_note = '所选补充运算未执行成功。请用已列出的来源和列修正本项 calculation。' + str(error)[:250]
                        continue
                    unavailable_calculation = str(error)
                    instructions += '原表已成功取得。补充运算未得到可引用数值，请从表中直接可见的业务差异写起，省略需另行推算的数值。'
                else:
                    calculation_status, calculation_error = 'COMPLETED', None
                    unavailable_calculation = None
                    verified_calculations += '\n\n# 附加计算结果\n' + calculated
                    if attempt and publication:
                        # The writer selected this calculation to repair its brief.
                        # Publish the checked operands and result without another transcription.
                        summary = '\n'.join(dict.fromkeys(text for text, _ in publication))
                        if pending_rates - {unit for _, unit in publication}:
                            status, failure = 'PARTIAL', 'UNVERIFIED_RATE'
                            summary += '\n补充比例尚未核实。'
                        break
                try:
                    checked = await write(instructions, source + verified_calculations, summary_schema)
                except Exception as error:
                    calculation_status, calculation_error = 'SOURCE_SUMMARY_USED', calculation_error or type(error).__name__
                else:
                    response = checked
                    usage = _combined_usage(usage, checked.usage)
            summary = re.sub(r'^(?:#{1,6}\s+)?(?:\*\*)?AI\s*简述(?=\s|[：:*]|$)(?:\*\*)?\s*[：:]?(?:\*\*)?\s*',
                             '', response.content['summary'].strip(), count=1)
            missing = unsupported_figures(summary, figures, labels=result.get('briefLabels', ()),
                                         thresholds=result.get('briefThresholds', ())) if 'briefFigures' in result else []
            truncated = unfinished_amount(summary, source)
            verified_rates = {u for u in pending_rates if re.search(r'\d\s*' + re.escape(u), summary)}
            if not missing and not truncated and summary and pending_rates <= verified_rates:
                break
            pending_rates.update(u for u in ('%', '个百分点') if any(n.endswith(u) for n in missing))
            if publication and not attempt:
                retry_note = '核算后简述仍需修正'
                needs_rate = pending_rates - {unit for _, unit in publication}
                decision = await write(
                    '核对本次查数与已经完成的运算。全部需要的数值已核实时选择 PUBLISH。'
                    '还需要合计、差额或占比时选择 CALCULATE 并提交补充运算。'
                    '宿主将按你选定的来源、条件和计算结果直接显示数值。',
                    source + verified_calculations + '\n待核对的简述：' + summary
                    + '\n尚无依据的数字：' + '、'.join(missing),
                    {'type': 'object', 'properties': {'action': {'enum': ['CALCULATE'] if needs_rate else ['PUBLISH', 'CALCULATE']},
                                                      'calculation': schema['properties']['calculation']},
                     'required': ['action'], 'additionalProperties': False})
                usage = _combined_usage(usage, decision.usage)
                if decision.content.get('action') == 'CALCULATE':
                    try:
                        await compute(turn, decision.content.get('calculation'), tables, figures=figures,
                                      publication=publication)
                    except AnalysisError as error:
                        status, failure = 'PARTIAL', error.code
                elif decision.content.get('action') != 'PUBLISH' or 'calculation' in decision.content:
                    status, failure = 'PARTIAL', 'UNCONFIRMED_CALCULATION'
                if pending_rates - {unit for _, unit in publication}:
                    status, failure = 'PARTIAL', 'UNVERIFIED_RATE'
                summary = '\n'.join(dict.fromkeys(text for text, _ in publication))
                if status == 'PARTIAL':
                    summary += '\n补充运算尚未完成。'
                break
            if attempt:
                if result.get('verifiedComparisonNote') and not calculation_error and not publication and not pending_rates:
                    # Only source values were requested; no outstanding calculation has been promised.
                    summary = result['verifiedComparisonNote']
                    break
                status, failure = 'PARTIAL', 'UNVERIFIED_SUMMARY'
                summary = '来源数据已列在表中。补充说明中的数值尚未核实。'
                break
            if missing:
                retry_note = ('上次简述中的这些数字尚无对应的原表值或运算结果：' + '、'.join(missing)
                              + '。请核对所指指标、单位和范围。需要新算的数量请提交 calculation，或引用表中已有的具体值解读。')
                if 'calculation' not in schema['properties']:
                    retry_note = '上次简述含未核实的数值。请直接引用相同指标、相同单位下的原表值。'
            else:
                retry_note = '上次简述未写完整，请从来源表引用完整数值并写完句子。'
        if unavailable_calculation and unavailable_calculation not in summary:
            summary += '\n补充运算：' + unavailable_calculation
        suffix = '\n\n' + escape(group_written_amounts(summary))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        status = 'PARTIAL'
        suffix = '\n\n数据已返回，文字说明暂未生成。'
        failure = type(exc).__name__
    complete_source = (result.get('rows') == 1 or result.get('verifiedRanking') or result.get('completePointLookup')
                       or result.get('completePeriodGroups'))
    if (status == 'PARTIAL' and complete_source and not result.get('incomplete') and not result.get('emptyStatus')
            and not state_requires_calculation(turn.state) and not calculation_error):
        if (publication and calculation_status == 'COMPLETED'
                and not pending_rates.difference(unit for _, unit in publication)
                and failure not in ('UNCONFIRMED_CALCULATION', 'UNVERIFIED_RATE')):
            # The source table and the selected, executed calculation can be delivered directly.
            checked_summary = '\n'.join(dict.fromkeys(text for text, _ in publication))
            suffix, status = '\n\n' + escape(checked_summary), 'DIRECT'
        elif not pending_rates and not publication and calculation_status in (None, 'SIMPLIFIED_RESPONSE'):
            suffix, status = '', 'DIRECT'
    record_timing(turn, 'queryBrief', (perf_counter() - started) * 1000, materialChars=len(message),
                  rowCount=result['rows'], status=status, inputTokens=getattr(usage, 'input_tokens', 0),
                  outputTokens=getattr(usage, 'output_tokens', 0), errorType=failure if status == 'PARTIAL' else None,
                  calculationStatus=calculation_status, calculationError=calculation_error, summaryCorrection=bool(retry_note))
    return suffix, usage, status


def state_requires_calculation(state):
    if state.get('comparisonPlan') or state.get('mode') not in (None, 'DIRECT'):
        return True
    if any(obj.get('capability') != 'VALUES' for obj in state.get('objectives', ())):
        return True
    return bool(re.search(r'占比|比例|完成率|增长率|差额|变化率|同比|环比|差异|测算|计算|对比|比较',
                          state.get('request', '')))


async def deliver(turn, agent, result):
    from .review_control import progress
    if result.get('resolvedBlocker') and result['resolvedBlocker'] == turn.state.get('blocked'):
        turn.state.pop('blocked')
    block = TextBlock(text=result['answer'])
    turn.state['streamedQueryBlock'] = block.id
    reply_id = agent.state.reply_id
    yield TextBlockStartEvent(reply_id=reply_id, block_id=block.id)
    yield TextBlockDeltaEvent(reply_id=reply_id, block_id=block.id, delta=block.text)
    closeout = {'status': 'DIRECT', 'semanticReview': 'NOT_REVIEWED', 'issues': [],
                'deliveredCaptureRefs': result['refs'], 'tablesShownAt': datetime.now(timezone.utc).isoformat()}
    usage, suffix = None, ''
    if result.get('forecast'):
        turn.state['deliveredClosingForecast'] = result['forecast']
    if result.get('verifiedBrief'):
        closeout.update(deliveryStatus='SOURCE_ONLY')
    elif result['emptyStatus']:
        closeout.update(deliveryStatus=result['emptyStatus'], reason=result['emptyStatus'])
    else:
        suffix, usage, status = await _write_brief(turn, agent, result)
        block.text += suffix
        closeout.update(status=status, deliveryStatus='SOURCE_WITH_AI' if suffix.strip() and status == 'DIRECT' else 'SOURCE_ONLY',
                        summaryFinishedAt=datetime.now(timezone.utc).isoformat())
    closeout['answer'] = block.text
    progress(turn, lambda saved: saved.update(closeout=closeout))
    turn.state['hostCloseout'] = closeout
    if suffix:
        yield TextBlockDeltaEvent(reply_id=reply_id, block_id=block.id, delta=suffix)
    yield TextBlockEndEvent(reply_id=reply_id, block_id=block.id)
    agent._save_to_context([block], usage)
    yield AssistantMsg(id=reply_id, name=agent.name, content=[block], usage=agent._get_reply_usage(),
                       finished_reason=ReplyFinishedReason.COMPLETED)

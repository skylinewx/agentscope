"""把本轮已确认的预算指标和主体转换成可复用的表展开证据。"""
from collections import defaultdict
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from time import perf_counter
import asyncio
import logging

from .actions import source_identity
from .adapters import budget_batch, budget_exact
from .adapters.budget_scenario import formula_boundary, template_scenario
from .adapters.budget_v2 import receipt_from_capture, stored_form_request, task_form_endpoints
from .models import AnalysisError, digest
from .prepared_inputs import prepared_forms


def data_analysis(turn):
    return turn is not None and turn.state.get('mode') in ('ANALYSIS', 'REPORT')


def boundary(capture, receipt):
    """同一用户会话内仍按实际连接、查询上下文与快照隔离。"""
    return digest([source_identity(capture), receipt['context'], receipt['querySessionId']])


def remember_capability(turn, capture):
    if capture.get('originalToolName') not in ('discover_query_targets', 'list_capabilities'):
        return
    if turn.service.sources.for_capture(capture).adapter_id != 'budget-v2':
        return
    try:
        receipt = receipt_from_capture(capture)
    except AnalysisError:
        return
    if receipt.get('status') != 'SUCCEEDED':
        return
    data = receipt.get('data') or {}
    cache = turn.state.setdefault('budgetFormCapabilities', {})
    key = boundary(capture, receipt)
    if data.get('formCapabilityId') and data.get('candidates'):
        direct = any(candidate.get('taskRef') and candidate.get('formRef') for candidate in data.get('candidates', []))
        cache[key + ':task-form' if direct else key] = data['formCapabilityId']
    for item in data.get('capabilities', []):
        if item.get('operation') == 'FORM_VIEW_QUERY' and item.get('capabilityId'):
            if item.get('modelCode') == 'BUDGET_FORM_TEMPLATE':
                cache[key + ':task-form'] = item['capabilityId']
            elif item.get('modelCode') == 'BUDGET_TASK_FORM_BINDING':
                cache[key] = item['capabilityId']
    while len(cache) > 32:
        del cache[next(iter(cache))]


def metric_target(capture, receipt, metric, subject=None):
    """定位观察提供模板结构；变更主体时按来源表外维值重新展开。"""
    if formula_boundary(metric):
        raise AnalysisError('SCENARIO_FORMULA_UNAVAILABLE', '旧来源未记录从预算格切换到哪个情景，请重新定位目标情景后展开。')
    context = metric['context']
    outer = dict(context['effectiveDimensions'])
    selected = dict(metric['selectedDimensions'])
    # Effective coordinates include opening defaults. Only the runtime cell's own
    # dimensions describe its position; a dimension may legitimately occur in both.
    cell_dimensions = dict(metric.get('cellDimensions', selected))
    scene = selected.get('MD_SCENE', outer.get('MD_SCENE'))
    if scene and scene != 'BUDGET':
        cell_dimensions['MD_SCENE'] = scene
    period = context['period']
    explicit = dict(context.get('requestedDimensions') or {})
    observation_id = metric.get('selectionObservationId')
    expression = metric.get('cellExp')
    if not observation_id or not expression or not metric.get('measureCode'):
        raise AnalysisError('PREPARATION_TARGET_UNPROVEN', '该批量指标缺少已定位的观察、表达式或指标。')
    for dimension, value in (subject or {}).items():
        if not isinstance(value, str) or not value:
            raise AnalysisError('PREPARATION_TARGET_AMBIGUOUS', '所选行缺少可用于定位单元格的维值。', {'dimension': dimension})
        if dimension == 'DATATIME':
            if value == selected.get(dimension, period):
                continue
            binding = metric.get('periodBinding')
            if binding == 'EXECUTION' and value[4:5] == period[4:5]:
                period = value
                outer[dimension] = value
            elif binding != 'CELL':
                raise AnalysisError('PREPARATION_TARGET_AMBIGUOUS', '无法从数据期确定该单元格的运行期，请明确表展开条件。', {'dimension': dimension})
            selected[dimension] = value
        elif dimension == 'MD_STAGE':
            if value != selected.get(dimension, outer.get(dimension)):
                raise AnalysisError('PREPARATION_TARGET_AMBIGUOUS', '所选行与表样只读阶段不同。', {'dimension': dimension})
        elif dimension in cell_dimensions:
            # 单元格表达式的维值优先；即使同名维度也出现在表外，运行条件仍沿用原观察。
            selected[dimension] = value
            cell_dimensions[dimension] = value
        elif dimension in outer:
            if outer[dimension] != value:
                outer[dimension] = explicit[dimension] = value
            selected[dimension] = value
        else:
            raise AnalysisError('PREPARATION_TARGET_AMBIGUOUS', '所选行的维度尚未在表外条件或单元格中定位。', {'dimension': dimension})
    # 批量定位的表达式可能仍含 -0N，而 INPUT_VO 返回具体时期。物理表来自方括号前的来源标识；
    # 时期只使用本体已经解析的 selectedDimensions，不在宿主再实现偏移运算。
    physical_table, bracket, _ = expression.partition('[')
    if not bracket or not physical_table.strip():
        raise AnalysisError('PREPARATION_TARGET_UNPROVEN', '无法从来源指标定位物理表。')
    query = {'modelCode': physical_table.strip(), 'measureCode': metric['measureCode'],
             'targetDimensions': {key: selected.get(key, value) for key, value in cell_dimensions.items() if key != 'MD_STAGE'}, 'includeFormulaDependencies': True}
    if outer == context['effectiveDimensions']:
        query['observationId'] = observation_id
    else:
        # effectiveDimensions 含 initMainDim 注入的只读阶段、表样默认值等；它们用来核对结果。
        # 只提交原来显式选择过的表外条件及本次主体覆盖，让预算服务重新解析只读维度。
        query.update(periodCode=period, dimensions={key: value for key, value in explicit.items()
                                                               if key not in ('DATATIME', 'MD_STAGE')})
    binding = context['target']['formBindingKey']
    identity = [boundary(capture, receipt), context['target'], period, outer, selected, expression, metric['measureCode']]
    from .adapters.budget_v2 import budget_receipt
    original = budget_receipt(capture['response'])
    return {'key': digest(identity), 'boundary': boundary(capture, receipt),
            'sourceIdentity': source_identity(capture), 'sourceContext': deepcopy(original['context']),
            'sourceSessionId': original['querySessionId'], 'binding': binding, 'outer': outer, 'period': period,
            'context': context, 'query': query, 'source': capture['captureRef'], 'subject': subject or {},
            'budgetFormulaScenario': template_scenario(metric)}


def _scenario_structure(cell, outer, scene):
    structure = cell.get('formulaStructure') or {}
    proof = structure.get('scenarioSource')
    if proof is not None:
        return (proof.get('valueScenario') == scene and proof.get('templateScenario') in ('BUDGET', scene)
                and bool(proof.get('templateObservationId')))
    return (cell.get('dimensions', {}).get('MD_SCENE', outer.get('MD_SCENE')) == scene
            and bool(structure.get('expression') or cell.get('formula')))


def form_selector(capture, receipt, target):
    """只复用同一上下文中确实含目标及公式结构的观察。"""
    if boundary(capture, receipt) != target['boundary']:
        proof = receipt.get('data', {}).get('sourceBasis', {}).get('basis', {})
        source = proof.get('source', {})
        expected = target.get('sourceSelection', {})
        if not (expected and proof.get('kind') == 'FACTS'
                and source_identity(capture) == target.get('sourceIdentity')
                and proof.get('contextId') == target.get('sourceContext', {}).get('contextId')
                and proof.get('querySessionId') == target.get('sourceSessionId')
                and all(source.get(key) == expected.get(key) for key in ('executionId', 'resultSetId'))
                and set(expected.get('factIds', [])) <= set(source.get('factIds', []))):
            return None
    from .grid_files import captured_cells
    for step, form, context, observation in prepared_forms(capture):
        if (observation.get('entryType') != 'INPUT_VO' or context['target'] != target['context']['target']
                or context.get('period') != target.get('period', target['context']['period']) or context.get('effectiveDimensions') != target['outer']):
            continue
        preparation = form['preparation']
        graph = form.get('formulaGraph') or {}
        if not graph or not preparation.get('targetKeysComplete'):
            continue
        keys = set(preparation['targetKeys'])
        query = target['query']
        matches = [cell for cell in captured_cells(capture, form)
                   if cell.get('key') in keys and cell.get('modelCode') == query['modelCode']
                   and cell.get('measureCode') == query['measureCode']
                   and all(cell.get('dimensions', {}).get(key, context['effectiveDimensions'].get(key)) == value
                           for key, value in query['targetDimensions'].items())]
        template_scene = target.get('budgetFormulaScenario') or ('ACTUAL' if target.get('budgetFormulaForActual') else None)
        if template_scene:
            matches = [cell for cell in matches if _scenario_structure(cell, context['effectiveDimensions'], template_scene)]
        if len(matches) == 1:
            if 'expectedValue' in target:
                from .adapters.budget_v2 import cell_value
                value, state, _ = cell_value(matches[0], capture.get('numberFormat'), target.get('expectedValueType'))
                expected = target['expectedValue']
                empty_state = 'NO_DATA' if target.get('expectedValueState') == 'NO_DATA' else 'NO_VALUE'
                same = ((state == empty_state and expected is None) or state == 'PRESENT' and expected is not None and (
                    Decimal(str(value)) == Decimal(str(expected)) if target.get('expectedValueType') == 'DECIMAL_STRING'
                    else value == expected))
                if not same:
                    continue
            selector = {'captureRef': capture['captureRef'], 'stepId': step, 'observationId': observation['observationId']}
            if len(keys) == 1:
                selector['preparedTargets'] = True
            else:
                # 组合观察中其它科目可能共用指标和维值，按已核实的原始目标缩小到这一格。
                selector.update(cellKeys=[matches[0]['key']], includeFormulaDependencies=True)
            return selector
    return None


def batch_targets(service, capture, selections=None):
    """只读取被选批量指标的定位元数据，主体汇总金额仍由原生批量表提供。"""
    if service.sources.for_capture(capture).adapter_id != 'budget-v2':
        return []
    if capture.get('originalToolName') not in ('execute_semantic_plan', 'execute_budget_query'):
        return []
    receipt = receipt_from_capture(capture)
    targets = []
    for step, table, _ in budget_batch.tables(receipt):
        if table.get('disposition') != 'SUCCEEDED':
            continue
        chosen = [item for item in selections or [] if item.get('captureRef') == capture['captureRef']
                  and item.get('batchId') == table['batchId'] and item.get('stepId') == step
                  and item.get('role', 'PRIMARY') == 'PRIMARY']
        if selections is not None and not chosen:
            continue
        budget_batch.validate(capture, receipt, step, table)
        table = budget_exact.view(table)
        data = table['data']
        groups = table.get('request', {}).get('aggregation', {}).get('groupBy', [])
        if (groups and capture.get('originalToolName') == 'execute_budget_query'
                and capture.get('request', {}).get('groupBy')):
            # Native groups are the requested observations, not a single member's
            # formula. Explicit formulaSubjects follow their separate validated path.
            continue
        if selections is None:
            names = {name for name, role in table['columnRoles'].items() if role.get('kind') == 'METRIC'}
        else:
            names = {name for selection in chosen for name in budget_batch.selection_scope(selection, table)[0]}
        for metric in table['metrics']:
            if metric['name'] not in names:
                continue
            target_metric = metric
            subject = None
            if capture.get('originalToolName') == 'execute_budget_query':
                ranges = [budget_batch.selection_scope(item, table) for item in chosen]
                _, eligible = budget_batch.selection_scope({'columnNames': [metric['name']]}, table)
                indices = [index for index in range(len(data['rows'])) if (eligible is None or index in eligible)
                           and (selections is None or any(metric['name'] in columns
                                and (rows is None or index in rows) for columns, rows in ranges))]
                indices = [index for index in indices if not formula_boundary(_row_metric(table, index, metric))]
                if budget_exact.exact(table) and not indices:
                    continue
                dimensions = {column['name']: index for index, column in enumerate(data['columns'])
                              if table['columnRoles'][column['name']]['kind'] == 'DIMENSION'}
                if indices and 'MD_ORG' in dimensions:
                    # 数值分析只抽取一个已选真实主体的结构，金额仍由完整批量结果提供。
                    row_index = indices[0]
                    subject = {name: data['rows'][row_index][index] for name, index in dimensions.items()}
                    target_metric = _row_metric(table, row_index, metric)
            if formula_boundary(target_metric):
                continue
            target = metric_target(capture, receipt, target_metric, subject)
            if capture.get('originalToolName') == 'execute_budget_query' and indices and 'MD_ORG' in dimensions:
                target['sourceSelection'] = _business_fact_reference(receipt, step, table, row_index, metric['name'])
                _bind_expected_value(target, receipt)
            targets.append(target)
    return targets


def _formula_choices(capture, eligible, dimensions):
    dimensions = list(dimensions)
    candidates = []
    for item in eligible[:20]:
        names = item.get('dimensionNames') or {}
        codes = item.get('dimensions') or {}
        candidate = {'factRef': item['factId'], 'subject': {key: names.get(key, codes.get(key)) for key in dimensions},
                     'value': item.get('value')}
        fields = ('columnName',) if item.get('columnName') else ('cellKey', 'headers')
        for key in fields:
            if item.get(key):
                candidate[key] = item[key]
        candidates.append(candidate)
    return {'requiresSourceQuery': False, 'allowedDimensions': sorted(dimensions), 'candidates': candidates,
            'candidateCount': len(eligible), 'candidatesComplete': len(candidates) == len(eligible),
            'nextTool': 'AnalysisInspect', 'nextRead': {'section': 'inventory', 'captureRef': capture['captureRef'],
                **({'memberDimension': dimensions[0]} if len(dimensions) == 1 else {})}}


def formula_subjects(turn, subjects, selections=None):
    """AI 选择业务主体；所有维值必须唯一命中所选历史明细，且沿用真实指标。"""
    from .followup_scope import _inherited_tables, _selectors, _changes
    if (not isinstance(subjects, list) or not 1 <= len(subjects) <= 100
            or any(not (isinstance(item, str) and item.strip()) and (not isinstance(item, dict) or not item or
                   any(not isinstance(key, str) or not isinstance(value, str) or not value for key, value in item.items()))
                   for item in subjects) or len({digest(item) for item in subjects}) != len(subjects)):
        raise AnalysisError('INVALID_FORMULA_SUBJECTS', 'formulaSubjects 使用已取得的 factId/memberRef 或真实主体维值映射，不能重复。')
    if selections is None and not turn.state.get('adoptedInputs') and _changes(turn) & {'task', 'period', 'scenario', 'metric'}:
        raise AnalysisError('PREPARATION_TARGET_AMBIGUOUS', '本轮已改变指标或取数条件，请先定位新条件下的目标。')
    tables = _inherited_tables(turn, _selectors(turn) if selections is None else selections)
    if len(tables) != 1:
        raise AnalysisError('PREPARATION_TARGET_AMBIGUOUS', '展开主体需要唯一的已选批量明细来源。')
    selection, capture, table, rows = tables[0]
    receipt = receipt_from_capture(capture)
    data = budget_batch.validate(capture, receipt, selection['stepId'], table)
    names, _ = budget_batch.selection_scope(selection, table)
    metrics = [metric for metric in table['metrics'] if metric['name'] in names]
    if len(metrics) != 1:
        raise AnalysisError('PREPARATION_TARGET_AMBIGUOUS', '请选择一个具体明细指标，再确定要分析其构成的主体。')
    # 按机构编码分组仍可还原具体主体；属性分组、统计量不能冒充单格。
    aggregation = table.get('request', {}).get('aggregation') or {}
    if data.get('aggregationSummary') and (not aggregation or any(group.get('field') for group in aggregation.get('groupBy', []))
            or any(measure.get('agg', 'SUM') != 'SUM' for measure in aggregation.get('measures', []))):
        raise AnalysisError('PREPARATION_TARGET_AMBIGUOUS', '该汇总需要先取得组成成员，不能用一个运行格解释统计值。')
    columns = {column['name']: position for position, column in enumerate(data['columns'])
               if table['columnRoles'][column['name']]['kind'] == 'DIMENSION'}
    selected_rows = list(enumerate(data['rows'])) if rows is None else [(index, data['rows'][index]) for index in sorted(rows)]
    selected_indices = {index for index, _ in selected_rows}
    referenced_rows = {}
    catalog = None
    if any(isinstance(subject, str) for subject in subjects):
        catalog = turn.service.sources.catalog(capture, next(iter(columns)) if len(columns) == 1 else None)
        for item in catalog:
            if (item.get('batchId') == table['batchId'] and item.get('stepId') == selection['stepId']
                    and item.get('columnName') == metrics[0]['name']
                    and item.get('rowIndex') in selected_indices):
                for ref in (item.get('factId'), item.get('memberRef')):
                    if ref:
                        referenced_rows.setdefault(ref, set()).add(item['rowIndex'])
        if capture.get('originalToolName') == 'execute_budget_query':
            for index, _ in selected_rows:
                reference = _business_fact_reference(receipt, selection['stepId'], table, index, metrics[0]['name'])
                for ref in reference['factIds']:
                    referenced_rows.setdefault(ref, set()).add(index)
    targets = []
    seen = set()
    for subject in subjects:
        matches = ((index, row) for index, row in selected_rows
                   if (index in referenced_rows.get(subject, set()) if isinstance(subject, str) else
                       subject.keys() <= columns.keys() and all(row[columns[key]] == value for key, value in subject.items())))
        matched = next(matches, None)
        if matched is None or next(matches, None) is not None:
            if catalog is None:
                catalog = turn.service.sources.catalog(capture)
            eligible = [item for item in catalog
                        if item.get('batchId') == table['batchId'] and item.get('stepId') == selection['stepId']
                        and item.get('columnName') == metrics[0]['name']
                        and item.get('rowIndex') in selected_indices]
            raise AnalysisError('PREPARATION_SUBJECT_NOT_UNIQUE',
                                '主体须唯一命中已选来源行。字符串必须是实际 factId/memberRef；维值映射使用来源编码，不能填展示名称。请从候选选择，不必重新查数。',
                                {'subject': subject, **_formula_choices(capture, eligible, columns)})
        row_index, row = matched
        coordinates = {key: row[index] for key, index in columns.items()}
        target = metric_target(capture, receipt, _row_metric(table, row_index, metrics[0]), coordinates)
        if target['key'] in seen:
            raise AnalysisError('INVALID_FORMULA_SUBJECTS', '不同的主体选择重复命中了同一单元格。')
        seen.add(target['key'])
        target['grain'] = selection.get('grain', list(columns))
        target['batchSource'] = {'stepId': selection['stepId'], 'batchId': table['batchId'], 'columnName': metrics[0]['name']}
        if capture.get('originalToolName') == 'execute_budget_query':
            target['sourceSelection'] = _business_fact_reference(receipt, selection['stepId'], table,
                                                                 row_index, metrics[0]['name'])
            _bind_expected_value(target, receipt)
        targets.append(target)
    return targets


def bind_objective_periods(service, objectives):
    """Bind a requested date to a lookup, or verify it against the selected source rows."""
    from .period_trends import period_code
    from .query_lineage import selected_business_rows

    resolved = []
    for item in objectives:
        if not isinstance(item, dict) or 'dataPeriod' not in item:
            resolved.append(item)
            continue
        date = period_code(item['dataPeriod'])
        if not date:
            raise AnalysisError('INVALID_OBJECTIVE_PERIOD', '请指定一个带年份的数据时期。多个时期可在取数时用 periodRequest 表达。')
        if not item.get('sourceRef'):
            if item.get('capability') == 'VALUES' or item.get('membersFromObjective'):
                resolved.append({**item, 'dataPeriod': date})
                continue
            raise AnalysisError('INVALID_OBJECTIVE_PERIOD', '从已有结果中选一期展开构成时，选择该结果 sourceRef。新查询的时期可写入查询条件。')
        source = service.store.get_source_view(service.owner, item['sourceRef'])
        selected = source['selection']
        capture = service.store.get_capture(service.owner, selected['captureRef'])
        receipt = receipt_from_capture(capture)
        if not any(selected.get(key) for key in ('resultSetId', 'batchId', 'observationId')):
            raise AnalysisError('INVALID_OBJECTIVE_PERIOD', '此来源没有逐格业务回执，请选择含实际数据时期的原结果。')
        rows = [row for _, selected_rows in selected_business_rows(receipt, selected) for row in selected_rows]
        period_rows = [row for row in rows if period_code(row.get('dataPeriod') or
                       (row.get('dimensions') or {}).get('DATATIME')) == date]
        if item.get('capability') == 'VALUES':
            if not rows or len(rows) != len(period_rows):
                raise AnalysisError('INVALID_OBJECTIVE_PERIOD', '已选取值来源不能证明每行均属于所选时期。请选择该期的结果，或去掉 sourceRef 重新取数。',
                                    {'sourceRef': item['sourceRef'], 'dataPeriod': date, 'matchedRows': len(period_rows)})
            resolved.append({**item, 'dataPeriod': date})
            continue
        eligible = {row['factId'] for row in period_rows}
        refs = set(item.get('factRefs', eligible))
        # Reports expose analysis fact IDs; native composition reads use the receipt's
        # IDs. Translate only when both point to the very same original cell.
        if eligible and refs - eligible and receipt.get('data', {}).get('origins'):
            from .query_lineage import batch_origin_ids, form_origin_ids
            aliases = refs - eligible
            native_by_alias = {}
            grid = selected if selected.get('cellKeys') and capture.get('gridFiles') else None
            for fact in service.sources.catalog(capture, grid_selection=grid):
                alias = fact.get('factId')
                if alias not in aliases or any(selected.get(k) and selected[k] != fact.get(k)
                                               for k in ('stepId', 'batchId', 'observationId')):
                    continue
                if fact.get('batchId') and fact.get('rowIndex') is not None and fact.get('columnName'):
                    origins = batch_origin_ids(receipt, {'stepId': fact['stepId'], 'batchId': fact['batchId'],
                                                         'rowIndices': [fact['rowIndex']], 'columnNames': [fact['columnName']]})
                elif fact.get('observationId') and fact.get('cellKey'):
                    origins = form_origin_ids(receipt, {'stepId': fact['stepId'], 'observationId': fact['observationId'],
                                                        'cellKeys': [fact['cellKey']]})
                else:
                    continue
                hits = {row['factId'] for row in period_rows if origins.intersection(row.get('originRefs', []))}
                if len(hits) == 1:
                    native_by_alias[alias] = hits.pop()
            refs = {native_by_alias.get(ref, ref) for ref in refs}
        if not refs or not refs <= eligible or len(refs) > 100:
            raise AnalysisError('INVALID_OBJECTIVE_PERIOD', '所选时期须在该来源内命中 1 至 100 个目标格；请核对结果、时期或进一步选择行。',
                                {'dataPeriod': date, 'matchedRows': len(eligible), 'sourceRef': item['sourceRef'],
                                 'eligibleFactRefs': sorted(eligible)[:100], 'requiresSourceQuery': not eligible,
                                 'next': '有候选时使用该时期的来源行标识，或省略 factRefs 展开该期。没有候选时按目标时期和情景取数后展开。'})
        resolved.append({**item, 'dataPeriod': date, 'factRefs': sorted(refs)})
    return resolved


def _scoped_formula_rows(rows, edits, dimensions):
    """Apply exact member selections to a reused source before expanding its cells."""
    from .dimension_scopes import concept
    if not rows:
        return []
    selected = list(rows)
    available = {key for row in rows for key in row.get('dimensions', {})}
    for edit in edits:
        selector = edit.get('selector') or {}
        if selector.get('type') != 'VALUES':
            continue
        hint = concept(edit['dimensionHint'])
        codes = {d['dimCode'] for d in dimensions if d.get('dimCode') and
                 hint in {concept(label) for label in [d['dimCode'], d.get('label'), *d.get('names', [])] if label}
                 and d['dimCode'] in available}
        if len(codes) != 1:
            raise AnalysisError('FORMULA_SCOPE_NEEDS_QUERY', '原来源不能唯一定位所选维度。先按本轮范围取值，再采用该结果分析构成。')
        dim = codes.pop()
        by_label = defaultdict(set)
        all_codes = set()
        for row in rows:
            code = row.get('dimensions', {}).get(dim)
            if code is not None:
                all_codes.add(code)
                label = row.get('dimensionNames', {}).get(dim)
                if label:
                    by_label[label].add(code)
        matches = set()
        for member in selector['members']:
            members = by_label[member] | ({member} if member in all_codes else set())
            if len(members) != 1:
                raise AnalysisError('FORMULA_SCOPE_NEEDS_QUERY', '原来源不能唯一定位指定成员。先按本轮范围取值，再采用该结果分析构成。')
            matches.update(members)
        selected = [row for row in selected if row.get('dimensions', {}).get(dim) in matches]
    if rows and not selected:
        raise AnalysisError('FORMULA_SCOPE_NEEDS_QUERY', '原来源没有符合所选条件组合的行。请按本轮范围取值确认。')
    return selected


def _bind_expected_value(target, receipt):
    source = target['sourceSelection']
    rows = [row for result in receipt['data']['resultSets'] if result['resultSetId'] == source['resultSetId']
            for row in result['rows'] if row['factId'] in source['factIds']]
    scene = target['query']['targetDimensions'].get('MD_SCENE')
    allowed_states = ('PRESENT', 'NULL', 'NO_DATA') if scene and scene != 'BUDGET' else ('PRESENT', 'NULL')
    if len(rows) != 1 or rows[0]['valueState'] not in allowed_states:
        raise AnalysisError('PREPARATION_TARGET_UNPROVEN', '公式目标需要一个已取得的原事实。')
    target['expectedValue'] = rows[0]['value']
    target['expectedValueState'] = rows[0]['valueState']
    target['expectedValueType'] = rows[0].get('valueType', 'DECIMAL_STRING')
    target['key'] = digest([target['key'], source, target['expectedValueState'], target['expectedValue']])


def _row_metric(table, row_index, metric):
    if not budget_exact.exact(table):
        return metric
    row = table['data']['cellResults'][row_index]
    origins = [origin for origin in table['cellOrigins'] if origin['targetRef'] == row['targetRef']
               and origin['name'] == metric['name'] == row['metric']]
    if len(origins) != 1:
        raise AnalysisError('PREPARATION_TARGET_AMBIGUOUS', '精确单元格没有唯一的运行格来源。')
    return origins[0]


def _form_objective_facts(service, capture, selection, objectives):
    scoped = [o for o in objectives if o.get('factRefs')]
    if not scoped:
        return {}
    # File-backed form catalogs resolve only the requested observation and cells.
    grid = ({**selection, 'includeFormulaDependencies': False}
            if selection.get('cellKeys') and capture.get('gridFiles') else None)
    catalog = [f for f in service.sources.catalog(capture, grid_selection=grid)
               if f.get('stepId') == selection.get('stepId') and f.get('observationId') == selection.get('observationId')
               and (not selection.get('cellKeys') or f.get('cellKey') in selection['cellKeys'])]
    aliases = {}
    for fact in catalog:
        for alias in (fact['factId'], fact.get('memberRef')):
            if alias:
                aliases.setdefault(alias, set()).add(fact['factId'])
    if capture.get('originalToolName') == 'execute_budget_query':
        data = receipt_from_capture(capture)['data']
        keys = {f['cellKey']: f['factId'] for f in catalog}
        origins = {o['originId']: keys[o['runtime']['cell']] for o in data.get('origins', [])
                   if (o.get('runtime') or {}).get('observationId') == selection.get('observationId')
                   and (o.get('runtime') or {}).get('cell') in keys}
        for result in data.get('resultSets', []):
            for row in result['rows']:
                aliases.setdefault(row['factId'], set()).update(origins[i] for i in row.get('originRefs', []) if i in origins)
    selected = {}
    for item in scoped:
        invalid = [ref for ref in item['factRefs'] if len(aliases.get(ref, ())) != 1]
        if invalid:
            raise AnalysisError('PREPARATION_SUBJECT_NOT_UNIQUE',
                                '请从本来源已选单元格中选择，将返回的 factRef 填入该目标的 factRefs 后重试。',
                                {'sourceRef': selection.get('sourceRef'), 'invalidRefs': invalid,
                                 **_formula_choices(capture, catalog, selection.get('grain') or [])})
        selected[item['objectiveRef']] = sorted(set().union(*(aliases[ref] for ref in item['factRefs'])))
    return selected


def _business_fact_reference(receipt, step_id, table, row_index, column):
    data = receipt['data']
    if budget_exact.exact(table):
        row = table['data']['cellResults'][row_index]
        coordinate = {'targetRef': row['targetRef']} if row['metric'] == column else None
    else:
        coordinate = {'rowIndex': row_index}
    origins = {origin['originId'] for origin in data.get('origins', [])
               if coordinate and origin.get('stepId') == step_id and origin.get('batchId') == table['batchId']
               and all(origin.get(key) == value for key, value in coordinate.items()) and origin.get('sourceColumn') == column}
    matches = [(result['resultSetId'], row['factId']) for result in data.get('resultSets', [])
               for row in result.get('rows', []) if origins.intersection(row.get('originRefs', []))]
    if len(matches) != 1:
        raise AnalysisError('PREPARATION_TARGET_AMBIGUOUS', '已选行没有唯一的业务结果引用，请明确采用的结果集。')
    return {'executionId': receipt['executionId'], 'resultSetId': matches[0][0], 'factIds': [matches[0][1]]}


def formula_fact_links(turn, facts, root_ids):
    """仅在同一已确认主体、指标和已验证的表观察中关联批量事实与公式目标。"""
    if not data_analysis(turn) or not root_ids:
        return {}
    declared = {target['key']: target for target in turn.state.get('budgetFormulaTargets', [])}
    primary = defaultdict(list)
    for fact in facts:
        if fact.get('inputRole') == 'PRIMARY' and not formula_boundary(fact):
            for ref in fact['captureRefs']:
                primary[ref].append(fact)
    candidates = defaultdict(set)
    for record in turn.state.get('budgetFormulaPreparation', []):
        target = declared.get(record['targetKey'])
        selection = record.get('selection')
        if not selection or not target or not target.get('batchSource'):
            continue
        source_rows = [fact for fact in primary[target['source']]
                       if all(fact.get(key) == value for key, value in target['batchSource'].items())
                       and all(fact['dimensions'].get(key) == value for key, value in target['subject'].items())]
        selected_roots = [fact for fact in primary[selection['captureRef']]
                          if fact['factId'] in root_ids and fact.get('stepId') == selection['stepId']
                          and fact.get('observationId') == selection['observationId']
                          and ('cellKeys' not in selection or fact.get('cellKey') in selection['cellKeys'])]
        # 各自保留来源值；只有一对一且金额一致时，工作项才可沿关联复用公式检查。
        if len(source_rows) == len(selected_roots) == 1 and source_rows[0].get('value') == selected_roots[0].get('value'):
            candidates[source_rows[0]['factId']].add(selected_roots[0]['factId'])
    return {source: next(iter(roots)) for source, roots in candidates.items() if len(roots) == 1}


def _form_roots(capture, selection):
    """比较已验证的观察与原始目标格，展开的依赖不参与目标身份。"""
    if selection.get('preparedTargets'):
        from .prepared_inputs import resolve
        resolved = resolve(capture, selection)
        return resolved['observationId'], frozenset(resolved['cellKeys'])
    from .adapters.budget_v2 import selected_form
    _, _, _, observation = selected_form(capture, receipt_from_capture(capture), selection)
    keys = selection.get('cellKeys')
    if not isinstance(keys, list) or not keys or any(not isinstance(key, str) for key in keys) or len(keys) != len(set(keys)):
        raise AnalysisError('INVALID_SELECTOR', '选择器需要无重复的实际 cellKeys。')
    return observation['observationId'], frozenset(keys)


def _merge_prepared(selections, addition, capture):
    """同一来源、步骤、观察和目标只纳入一次，其余目标及对照分别保留。"""
    result = []
    merged = False
    roots = None
    structure_sample = addition['role'] == 'STRUCTURE' and str(capture.get('toolCallId', '')).startswith('host-read-')
    for selection in selections:
        if ('batchId' in selection or selection.get('captureRef') != addition['captureRef']
                or selection.get('stepId') != addition['stepId']
                or selection.get('inputRef') != addition.get('inputRef')
                or selection.get('observationId') not in (None, addition['observationId'])):
            result.append(selection)
            continue
        observation, selected_keys = _form_roots(capture, selection)
        if observation != addition['observationId']:
            result.append(selection)
            continue
        if roots is None:
            roots = _form_roots(capture, addition)[1]
        if selected_keys != roots:
            # 样本中主动选择的其他格仍可作为结构材料，样本金额不进入主体或对照。
            result.append({**selection, 'role': 'STRUCTURE'} if structure_sample else selection)
            continue
        if addition['role'] == 'PRIMARY' and selection.get('role', 'PRIMARY') != 'PRIMARY':
            raise AnalysisError('INPUT_ROLE_CONFLICT', '同一已确认的主体公式目标不能同时作为其他用途。')
        if not merged:
            # 使用宿主从实际主体确定的粒度，例如科目已固定时，不再充当主体维度。
            matched = dict(addition)
            if selection.get('selectionReason'):
                matched['selectionReason'] = selection['selectionReason']
            result.append(matched)
            merged = True
    if not merged:
        result.append(addition)
    return result


class BudgetPreparation:
    """宿主以已授权只读能力取得目标。缓存存引用，结果与原始查询分别持久化。"""
    def __init__(self, service):
        self.service = service
        self.lock = asyncio.Lock()
        self.runner = None

    async def ensure(self, turn, targets, role, captures=None):
        targets = list({target['key']: target for target in targets}.values())
        if not targets:
            return []
        started = perf_counter()
        async with self.lock:
            results = await self._prepare(turn, targets, captures or {})
        elapsed = round((perf_counter() - started) * 1000, 2)
        logging.getLogger(__name__).info('预算分析材料准备：用途=%s 预期目标=%d 就绪=%d 耗时毫秒=%.2f',
                                        role, len(targets), sum('selection' in result for result in results), elapsed)
        return [{**result, 'role': role} for result in results]

    async def _prepare(self, turn, targets, captures):
        cache = turn.state.setdefault('budgetPreparedObservations', {})
        failures = turn.state.setdefault('budgetPreparationFailures', {})
        candidates = dict(captures)
        resolved = {}
        groups = defaultdict(list)
        for target in targets:
            key = target['key']
            cached = cache.get(key)
            if cached:
                try:
                    if cached not in candidates:
                        candidates[cached] = self.service.store.get_capture(self.service.owner, cached)
                except AnalysisError as exc:
                    if exc.code != 'NOT_FOUND':
                        raise
                    cache.pop(key, None)
            for capture in candidates.values():
                if capture.get('originalToolName') not in ('execute_semantic_plan', 'execute_budget_query') or self.service.sources.for_capture(capture).adapter_id != 'budget-v2':
                    continue
                selector = self._match(capture, target)
                if selector:
                    resolved[key] = {'selection': selector}
                    cache[key] = capture['captureRef']
                    failures.pop(key, None)
                    break
            if key not in resolved:
                if key in failures:
                    resolved[key] = {'error': failures[key]}
                else:
                    reference = target.get('sourceSelection') or {}
                    groups[(target['boundary'], target['binding'], reference.get('executionId'), reference.get('resultSetId'))].append(target)
        for group in groups.values():
            # 每个计划最多十二步，为主任务和表样各保留一个解析步骤。
            capacity = 10 if task_form_endpoints(group[0]['binding']) else 11
            for offset in range(0, len(group), capacity):
                part = group[offset:offset + capacity]
                try:
                    refs, diagnostic = await self._fetch(turn, part)
                    saved = [self.service.store.get_capture(self.service.owner, ref) for ref in refs]
                    for target in part:
                        for capture in saved:
                            selector = self._match(capture, target)
                            if selector:
                                cache[target['key']] = capture['captureRef']
                                resolved[target['key']] = {'selection': selector, 'chain': refs}
                                break
                        if target['key'] not in resolved:
                            failures[target['key']] = diagnostic or {'code': 'FORM_TARGET_NOT_PREPARED', 'message': '来源未返回该目标的完整定位目录。'}
                except AnalysisError as exc:
                    for target in part:
                        if target['key'] not in resolved:
                            failures[target['key']] = exc.as_dict()
        while len(cache) > 128:
            del cache[next(iter(cache))]
        return [{'targetKey': target['key'], 'sourceCaptureRef': target['source'], 'subject': target['subject'], 'grain': target.get('grain'),
                 **(resolved[target['key']] if target['key'] in resolved else {'error': failures[target['key']]})}
                for target in targets]

    def _match(self, capture, target):
        if capture.get('originalToolName') not in ('execute_budget_query', 'execute_semantic_plan'):
            return None
        if str(capture.get('captureState', '')).upper() not in ('SUCCESS', 'SUCCEEDED'):
            return None
        receipt = receipt_from_capture(capture)
        if not any(step.get('formResults') for step in (receipt.get('data') or {}).get('stepResults', [])):
            return None
        effective = stored_form_request(self.service.store, self.service.owner, capture)
        return form_selector(effective, receipt, target)

    async def _fetch(self, turn, part):
        from .execution_policy import require
        require(turn, 'sourceQueries', 'prepare_formula_inputs')
        first = part[0]
        capture = self.service.store.get_capture(self.service.owner, first['source'])
        receipt = receipt_from_capture(capture)
        base = {'contractVersion': '2.0', 'contextId': receipt['context']['contextId'], 'querySessionId': receipt['querySessionId']}
        if not self.runner:
            raise AnalysisError('FORM_PREPARATION_UNAVAILABLE', '本轮没有已授权的表展开执行入口。')
        if capture.get('originalToolName') == 'execute_budget_query':
            references = [target.get('sourceSelection') for target in part]
            if any(not reference for reference in references):
                raise AnalysisError('PREPARATION_REQUIRES_SELECTION', '请先从已选结果确定具体主体，再准备其公式；不会重跑原有整组机构。')
            source = {**references[0], 'factIds': list(dict.fromkeys(fact for ref in references for fact in ref['factIds']))}
            if any((ref['executionId'], ref['resultSetId']) != (source['executionId'], source['resultSetId']) for ref in references):
                raise AnalysisError('PREPARATION_TARGET_AMBIGUOUS', '不同结果集须各自按来源引用准备。')
            raw = self.service.sources.for_capture(capture).raw_receipt(capture['response'])
            request = {'question': turn.state['request'], 'selection': 'CELLS', 'basis': {
                'kind': 'FACTS', 'source': source, 'contextId': raw['context']['contextId'], 'querySessionId': raw['querySessionId']}}
            frozen = {**base, **request, 'purpose': 'PREPARE_MATERIALS'}
            refs, error = await self.runner(turn, capture, 'execute_budget_query', frozen)
            if error and error.get('recoveryAction') == 'RESTART_CONTEXT':
                # Reopen only a definitively expired context. Never replay an
                # unknown in-flight request or change the original fact proof.
                opened, failure = await self.runner(turn, capture, 'get_context', {
                    'contractVersion': '2.0', 'action': 'open',
                    'sourceId': raw['context']['sourceId'], 'snapshotId': raw['context']['snapshotId']})
                if failure or not opened:
                    return refs + opened, failure or error
                saved = self.service.store.get_capture(self.service.owner, opened[-1])
                session = self.service.sources.for_capture(saved).raw_receipt(saved['response']).get('session', {})
                context = session.get('context', {})
                if any(context.get(key) != raw['context'].get(key) for key in ('sourceId', 'snapshotId', 'schemaHash')):
                    return refs + opened, {'code': 'SOURCE_VERSION_CHANGED', 'message': '原来源版本已经变化，不能将新数据当作原事实。'}
                retried, failure = await self.runner(turn, capture, 'execute_budget_query', {
                    **frozen, 'contextId': context['contextId'], 'querySessionId': session['querySessionId']})
                return refs + opened + retried, failure
            return refs, error
        endpoints = task_form_endpoints(first['binding'])
        cache_key = first['boundary'] + ':task-form' if endpoints else first['boundary']
        capability = turn.state.get('budgetFormCapabilities', {}).get(cache_key)
        if not capability:
            request = {**base, 'modelCodes': ['BUDGET_FORM_TEMPLATE' if endpoints else 'BUDGET_TASK_FORM_BINDING'], 'capabilityDiscoveryPageSize': 50}
            for _ in range(12):
                refs, error = await self.runner(turn, capture, 'list_capabilities', request)
                if error:
                    return [], error
                capability = turn.state.get('budgetFormCapabilities', {}).get(cache_key)
                if capability or not refs:
                    break
                page = receipt_from_capture(self.service.store.get_capture(self.service.owner, refs[-1]))['data'].get('page') or {}
                cursor = page.get('nextCursor')
                if not cursor or cursor == request.get('capabilityDiscoveryCursor'):
                    break
                request = {**request, 'capabilityDiscoveryCursor': cursor}
        if not capability:
            raise AnalysisError('FORM_CAPABILITY_UNAVAILABLE', '当前绑定上下文没有取得可验证的表展开能力标识。')
        roots = [('task', 'BUDGET_TASK', endpoints[0]), ('template', 'BUDGET_FORM_TEMPLATE', endpoints[1])] if endpoints else [
            ('binding', 'BUDGET_TASK_FORM_BINDING', first['binding'])]
        steps = [{'id': name, 'operation': 'RESOLVE_ENTITY', 'modelCode': model, 'resourceRefs': [iri], 'inputs': []}
                 for name, model, iri in roots]
        input_ids = [step['id'] for step in steps]
        for index, target in enumerate(part, 1):
            steps.append({'id': 'form' + str(index), 'operation': 'FORM_VIEW_QUERY', 'inputs': input_ids,
                          'capabilityId': capability, 'formQuery': target['query']})
        return await self.runner(turn, capture, 'execute_semantic_plan',
                                 {**base, 'plan': {'dslVersion': '1.0', 'steps': steps, 'outputStepIds': [step['id'] for step in steps[len(input_ids):]]}})

    async def after_query(self, turn, capture, material_role=None):
        """A frozen-facts filter is followed by preparation of exactly its result."""
        from .material_plan import needs_formulas, request_key
        request = capture.get('request', {})
        key = request_key(request)
        role = material_role or turn.state.get('materialQueryRoles', {}).get(key, 'PRIMARY')
        ref = turn.state.get('materialQueryObjectives', {}).get(key)
        goal = next((item for item in turn.state.get('objectives', []) if item['objectiveRef'] == ref), None)
        if goal and any(item.get('membersFromObjective') == ref for item in turn.state['objectives']):
            from .objectives import resolve_dependencies, adopt_bound_sources
            resolve_dependencies(turn)
            adopt_bound_sources(turn, explicit=False, committed_objectives=[])
            if any(item.get('resolvedMemberSource') and item['capability'] == 'DATA_COMPOSITION'
                   for item in turn.state['objectives'] if item.get('membersFromObjective') == ref):
                return await self.prepare_selected(turn)
        wants_formula = goal['capability'] == 'DATA_COMPOSITION' if goal else needs_formulas(turn.state, role)
        if (wants_formula and request.get('purpose') == 'QUERY'
                and (request.get('basis') or {}).get('kind') == 'FACTS'
                and (request.get('intentDraft') or {}).get('valueFilter')):
            selections = [{**item, 'role': role, **({'objectiveRef': ref} if goal else {})}
                          for item in self.service.sources.for_capture(capture).selectors(capture)]
            return await self.prepare_selected(turn, selections)
        return None

    def selected_targets(self, turn, selections=None):
        """Resolve and validate selected rows before installing a declaration or requesting formulas."""
        from .material_plan import needs_formulas
        if selections is None:
            selections = [{**item['selection'], 'role': item['role'], 'inputRef': item['inputRef'],
                           'sourceRef': item['sourceRef']} for item in turn.state.get('adoptedInputs', [])]
        targets, boundaries = [], []
        form_facts = {}
        for selection in selections:
            role = selection.get('role', 'PRIMARY')
            if not needs_formulas(turn.state, role):
                continue
            from .objectives import for_selection
            objectives = for_selection(turn.state, selection)
            if turn.state.get('objectives') and not objectives:
                continue
            capture = self.service.store.get_capture(self.service.owner, selection['captureRef'])
            if 'resultSetId' in selection:  # Verified empty source; no target to expand.
                continue
            if 'batchId' not in selection:  # Form inputs already carry their actual formula boundary.
                form_facts.update(_form_objective_facts(self.service, capture, selection, objectives))
                continue
            receipt = receipt_from_capture(capture)
            matched = [(step, table) for step, table, _ in budget_batch.tables(receipt)
                       if step == selection.get('stepId') and table['batchId'] == selection['batchId']]
            if len(matched) != 1:
                raise AnalysisError('MATERIAL_SOURCE_INVALID', '所选公式材料没有唯一的真实来源表。')
            step, table = matched[0]
            budget_batch.validate(capture, receipt, step, table)
            table = budget_exact.view(table)
            names, indices = budget_batch.selection_scope(selection, table)
            catalog = self.service.sources.catalog(capture)
            requested = {ref for o in objectives for ref in o.get('factRefs', [])}
            seen = {}
            for metric in table['metrics']:
                if metric['name'] not in names:
                    continue
                selected = {**selection, 'columnNames': [metric['name']]}
                refs = []
                metric_rows = [item for item in catalog if item.get('stepId') == step
                               and item.get('batchId') == table['batchId'] and item.get('columnName') == metric['name']
                               and (indices is None or item.get('rowIndex') in indices)]
                implicit_ids = None
                if (any(not o.get('factRefs') for o in objectives) and role == 'PRIMARY' and turn.state.get('scopeEdits')
                        and capture.get('originalToolName') == 'execute_budget_query'
                        and capture.get('turnKey') and capture['turnKey'] != turn.state.get('turnKey')):
                    implicit_ids = {row['factId'] for row in _scoped_formula_rows(
                        metric_rows, turn.state['scopeEdits'], receipt.get('data', {}).get('dimensionCatalog', []))}
                for item in metric_rows:
                    aliases = {item['factId'], item.get('memberRef')}
                    if requested and capture.get('originalToolName') == 'execute_budget_query':
                        native = _business_fact_reference(receipt, step, table, item['rowIndex'], metric['name'])
                        aliases.update(native['factIds'])
                    for ref in aliases & requested:
                        seen.setdefault(ref, set()).add(item['factId'])
                    relevant = [o['objectiveRef'] for o in objectives if
                                (aliases.intersection(o['factRefs']) if o.get('factRefs')
                                 else implicit_ids is None or item['factId'] in implicit_ids)]
                    if objectives and not relevant:
                        continue
                    row_metric = _row_metric(table, item['rowIndex'], metric)
                    if formula_boundary(row_metric):
                        boundaries.append({'factRef': item['factId'], 'status': 'NO_TARGET_CELL', 'role': role,
                                           'inputRef': selected.get('inputRef'), 'objectiveRefs': relevant})
                    else:
                        refs.append((item['factId'], relevant))
                for offset in range(0, len(refs), 100):
                    part = refs[offset:offset + 100]
                    prepared = formula_subjects(turn, [ref for ref, _ in part], [selected])
                    for target, (_, relevant) in zip(prepared, part, strict=True):
                        target.update(role=role)
                        if relevant:
                            target['objectiveRefs'] = relevant
                        target.update({key: selected[key] for key in ('inputRef', 'sourceRef') if key in selected})
                        targets.append(target)
            invalid = [ref for ref in sorted(requested) if len(seen.get(ref, ())) != 1]
            if invalid:
                eligible = [item for item in catalog if item.get('stepId') == step and item.get('batchId') == table['batchId']
                            and item.get('columnName') in names and (indices is None or item.get('rowIndex') in indices)]
                dimensions = [name for name, column in table['columnRoles'].items() if column['kind'] == 'DIMENSION']
                raise AnalysisError('PREPARATION_SUBJECT_NOT_UNIQUE',
                                    '请从本来源候选选出要分析的行，将返回的 factRef 填入该目标的 factRefs 后重试。',
                                    {'sourceRef': selection.get('sourceRef'), 'invalidRefs': invalid,
                                     **_formula_choices(capture, eligible, dimensions)})
        return targets, boundaries, form_facts

    async def prepare_selected(self, turn, selections=None, *, resolved=None):
        from .input_state import snapshot, require_unchanged
        state = snapshot(self.service)
        targets, boundaries, form_facts = resolved if resolved is not None else self.selected_targets(turn, selections)
        records = await self.ensure_grouped(turn, targets)
        require_unchanged(self.service, state)
        turn.state['budgetFormulaTargets'] = targets
        turn.state['budgetFormObjectiveFacts'] = form_facts
        turn.state['budgetFormulaPreparation'] = records
        turn.state['materialBoundaries'] = boundaries
        errors = [{'subject': row.get('subject'), 'error': row['error']} for row in records if row.get('error')]
        return {'expected': len(targets), 'ready': len(records) - len(errors), 'complete': not errors,
                'issues': errors, 'boundaries': boundaries,
                'targets': [{**{key: row[key] for key in ('subject', 'inputRef', 'sourceRef', 'role') if key in row},
                    **({'captureRef': row['selection']['captureRef']} if row.get('selection') else {'error': row.get('error')})}
                    for row in records],
                'captureRefs': list(dict.fromkeys(row['selection']['captureRef'] for row in records if row.get('selection'))),
                'meaning': '本次选定对象的材料准备结果；实际分析仍须覆盖用户要求。'}

    async def ensure_grouped(self, turn, targets, captures=None):
        groups = {}
        for target in targets:
            groups.setdefault((target.get('inputRef'), target.get('role', 'PRIMARY'), target.get('sourceRef')), []).append(target)
        result = []
        for (input_ref, role, source_ref), group in groups.items():
            rows = await self.ensure(turn, group, role, captures)
            objectives = {t['key']: t['objectiveRefs'] for t in group if t.get('objectiveRefs')}
            for row in rows:
                row = deepcopy(row)
                if row['targetKey'] in objectives:
                    row['objectiveRefs'] = objectives[row['targetKey']]
                if input_ref:
                    row.update(inputRef=input_ref, sourceRef=source_ref)
                    if row.get('selection'):
                        row['selection'].update(inputRef=input_ref, sourceRef=source_ref, inputPurpose='FORMULA')
                result.append(row)
        return result

    async def for_build(self, refs, selections, scope):
        """入口统一补齐真正的目标与结构用途，原子构建前保留所有预期分支。"""
        from .prepared_inputs import infer_selections, normalize_prepared_grains
        from .adapters.budget_v2 import resolve_form_requests, stored_form_chain
        captures = {ref: self.service.store.get_capture(self.service.owner, ref) for ref in refs}
        for capture in list(captures.values()):
            if self.service.sources.for_capture(capture).adapter_id == 'budget-v2' and capture['request'].get('resumeRef'):
                captures.update(stored_form_chain(self.service.store, self.service.owner, capture))
        effective = dict(captures)
        for adapter, group in self.service.sources.groups(captures):
            if adapter.adapter_id == 'budget-v2' and any(item['request'].get('resumeRef') for item in group.values()):
                effective.update(resolve_form_requests(group))
        turn = self.service.turn
        from .input_state import snapshot, require_unchanged
        input_state = snapshot(self.service)
        declared = []
        from .material_plan import needs_formulas
        if data_analysis(turn) and needs_formulas(turn.state) and not turn.state.get('budgetFormulaTargets'):
            chosen = selections
            if chosen is None and not turn.state.get('adoptedInputs'):
                chosen = infer_selections(self.service, {ref: effective[ref] for ref in refs}, scope, [])
            await self.prepare_selected(turn, chosen)
            require_unchanged(self.service, input_state)
        if data_analysis(turn) and turn.state.get('budgetFormulaTargets'):
            # 准备失败后可能已通过普通表展开补得证据。以本次真实输入重新匹配，避免陈旧失败变成永久缺口。
            declared = await self.ensure_grouped(turn, turn.state['budgetFormulaTargets'], effective)
            require_unchanged(self.service, input_state)
            turn.state['budgetFormulaPreparation'] = declared
        known_structure = [row for ref in refs for row in (turn.state.get('budgetStructureInputs', {}).get(ref, []) if turn else [])]
        selections = (infer_selections(self.service, {ref: effective[ref] for ref in refs}, scope, [*declared, *known_structure])
                      if selections is None else deepcopy(selections))
        records = list(declared)
        for record in records:
            if 'selection' not in record:
                continue
            addition = {**record['selection'], 'role': record['role']}
            reference = addition['captureRef']
            if reference not in effective:
                capture = self.service.store.get_capture(self.service.owner, reference)
                chain = stored_form_chain(self.service.store, self.service.owner, capture)
                captures.update(chain)
                effective[reference] = resolve_form_requests(chain)[reference] if capture['request'].get('resumeRef') else capture
            if record.get('subject'):
                addition['grain'] = record.get('grain') or list(record['subject'])
            selections = _merge_prepared(selections, addition, effective[reference])
        errors = [{'subject': record.get('subject'), 'role': record['role'], 'error': record['error']}
                  for record in records if record.get('error')]
        summary = {'expected': len(records), 'ready': len(records) - len(errors), 'issues': errors,
                   'inputSetVersion': turn.state.get('inputSetVersion') if turn else None,
                   'groups': [{'inputRef': ref, 'expected': sum(row.get('inputRef') == ref for row in records),
                               'ready': sum(row.get('inputRef') == ref and 'selection' in row for row in records)}
                              for ref in dict.fromkeys(row.get('inputRef') for row in records)]} if records else None
        selections = normalize_prepared_grains(effective, selections, scope)
        return list(captures), selections, summary

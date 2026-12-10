"""消费本体定位的目标；不推断业务范围，不复制公式计算引擎。"""
from copy import deepcopy

from .budget_dimensions import catalog_model_codes
from .models import AnalysisError
from .material_plan import needs_formulas


def clear_formula_inputs(state):
    for key in ('budgetFormulaTargets', 'budgetFormulaPreparation', 'budgetFormObjectiveFacts', 'materialBoundaries'):
        state.pop(key, None)


def task_basis(service):
    """Bind input preparation to actual intent/roles, not mutable display labels."""
    from .models import digest
    state = service.turn.state if service.turn else {}
    # Grouping/order describe use of the frozen data, not its identity. A real
    # selection change still changes inputSetVersion/adoptedInputs/scopeEdits.
    intent = {key: value for key, value in state.get('queryIntent', {}).items()
              if key not in ('grouping', 'order')}
    return digest({**{key: state.get(key) for key in ('turnKey', 'request',
                   'inputSetVersion', 'adoptedInputs', 'scopeEdits')}, 'queryIntent': intent,
                   **({'objectives': state['objectives']} if state.get('objectives') else {})})


def usable_input(value):
    state = value.get('valueState')
    return (value.get('calculationValidation', 'PASS') == 'PASS' and value.get('precision') != 'display_only'
            and (state in ('PRESENT', 'NO_VALUE', 'NOT_APPLICABLE')
                 or bool(value.get('factId')) and state in ('NULL', 'NO_DATA') and value.get('value') is None))


def freeze_input_set(service, artifact=None, *, files=(), examples=2):
    """Freeze the complete confirmed set; scripts choose their calculation subset."""
    from .python_analysis import input_record
    from .input_contract import field_catalog
    records = []
    unavailable = []
    for value in (artifact or {}).get('facts', []) + (artifact or {}).get('derivedValues', []):
        ref = value.get('factId', value.get('derivedId'))
        if not usable_input(value):
            unavailable.append({'ref': ref, 'valueState': value.get('valueState'),
                                'calculationValidation': value.get('calculationValidation')})
        else:
            records.append(input_record(ref, value, (artifact or {}).get('facts')))
    files = [{key: deepcopy(value) for key, value in item.items() if key != '_path'} for item in files]
    captures = list(dict.fromkeys([*(artifact or {}).get('captureRefs', []),
                                  *(item['captureRef'] for item in files if item.get('captureRef'))]))
    record = {'contract': 'ANALYSIS_INPUT_SET_V1', 'analysisRef': (artifact or {}).get('analysisRef'),
              'taskBasis': task_basis(service), 'records': records, 'files': files,
              'captureRefs': captures, 'unavailable': unavailable,
              'scope': deepcopy((artifact or {}).get('scope', {}))}
    ref = service.store.save_input_set(service.owner, record)
    catalog = field_catalog(records + files, examples=examples)
    catalog['sampleRead'] = {'section': 'inputFields', 'inputSetRef': ref, 'limit': 2}
    return {'inputSetRef': ref, 'inputCount': len(records) + len(files),
            'pythonInputCatalog': catalog, 'unavailableInputs': unavailable}


async def prepare_input_set(service, *, analysisRef=None, captureRefs=None, selections=None,
                            scope=None, operations=None, fileInputs=None, gridInputs=None,
                            requestKey=None, componentInputs=None):
    from .python_products import load_files
    from .grid_files import resolve_input
    from .input_state import snapshot, require_unchanged, validate_analysis
    expected = snapshot(service)
    built = {}
    component_summary = None
    component_selections = []
    if componentInputs is not None:
        from .component_inputs import select_components
        if any(v is not None for v in (analysisRef, captureRefs, selections, gridInputs, fileInputs, operations)):
            raise AnalysisError('INPUT_SET_SELECTION', '按公式分项准备输入时，仅填写 componentInputs、requestKey 和可选 scope。')
        refs = componentInputs['captureRefs']
        if not refs or len(refs) != len(set(refs)) or len(refs) > service.store.limits.max_selections:
            raise AnalysisError('CAPTURE_LIMIT', '分项来源回执需非空、不重复并在容量内。')
        captures = [service.store.get_capture(service.owner, ref) for ref in refs]
        component_selections, component_summary = select_components(captures, componentInputs['memberDimension'], componentInputs.get('periods'))
        goal = service.turn.state.get('goal') or service.turn.state['request']
        scope = scope or {'label': goal, 'selectionReason': goal, 'contextMode': 'COMPOSITE'}
    if analysisRef and any(value is not None for value in (captureRefs, selections, scope)):
        raise AnalysisError('INPUT_SET_SELECTION', '已有分析与新的来源选择二选一。')
    if selections is not None and captureRefs is None:
        if not selections or any(not isinstance(s, dict) or not isinstance(s.get('captureRef'), str)
                                or not s['captureRef'] for s in selections):
            raise AnalysisError('INPUT_SET_SELECTION', '每个选区需要指明所属的真实回执 captureRef。')
        captureRefs = list(dict.fromkeys(s['captureRef'] for s in selections))
    if captureRefs is not None or operations or component_selections:
        if not requestKey:
            raise AnalysisError('INPUT_SET_SELECTION', '准备新的来源或前置运算时提供 requestKey。')
        supplemental = {'_component_selections': component_selections} if component_selections else {}
        built = await service.build(captureRefs, selections, scope, operations or [],
                                    'prepare-input:' + requestKey, baseAnalysisRef=analysisRef, **supplemental)
        analysisRef = built['analysisRef']
    artifact = service.store.get_analysis(service.owner, analysisRef) if analysisRef else None
    if artifact:
        validate_analysis(service, artifact)
    if gridInputs is not None and (not isinstance(gridInputs, list) or not 1 <= len(gridInputs) <= 20):
        raise AnalysisError('GRID_INPUT_LIMIT', '准备 1—20 个已捕获网格。')
    files = load_files(service, fileInputs or []) + [resolve_input(service, item) for item in gridInputs or []]
    if not artifact and not files:
        raise AnalysisError('INPUT_SET_SELECTION', '请先明确来源；不会自动选择最近一次查询。')
    if len({item['ref'] for item in files}) != len(files):
        raise AnalysisError('INPUT_SET_SELECTION', '同一文件不能重复准备。')
    require_unchanged(service, expected)
    if component_summary:
        wanted = {(s['captureRef'], s['observationId'], key) for s in component_selections for key in s['cellKeys']}
        facts = [f for f in artifact['facts'] if any((ref, f.get('observationId'), f.get('cellKey')) in wanted
                 for ref in f.get('captureRefs', []))]
        if len(facts) != component_summary['cellCount']:
            raise AnalysisError('COMPONENT_BINDING', '冻结输入与来源分项格数不一致。')
        artifact = {**artifact, 'facts': facts, 'derivedValues': []}
    result = freeze_input_set(service, artifact, files=files)
    if artifact:
        from .allocation_material import component_history_plans
        window = service.turn.state.get('allocationHistory') if service.turn else None
        plans = component_history_plans(service, artifact, window, result['inputSetRef'])
        if plans:
            result['monthlyPlanOptions'] = plans
    if not component_summary and not files:
        # Dependency reads performed by build belong to the same selected source.
        # Expose their references without silently adding them to this frozen set.
        for key in ('allocationInputs', 'allocationSourceIssue'):
            if key in built:
                result[key] = built[key]
    if component_summary:
        result['componentCoverage'] = component_summary
    return result


def prepared_forms(capture):
    from .adapters.budget_v2 import receipt_from_capture, form_rows, validate_form_request
    receipt = receipt_from_capture(capture)
    for step, form in form_rows(receipt):
        preparation = form.get('preparation')
        if not isinstance(preparation, dict):
            continue
        context, observation = validate_form_request(capture, receipt, step, form)
        count, keys = preparation.get('targetCount'), preparation.get('targetKeys')
        if (type(count) is not int or count < 0 or not isinstance(keys, list)
                or any(not isinstance(key, str) for key in keys) or len(set(keys)) != len(keys)
                or len(keys) > count or preparation.get('targetKeysComplete') is True and len(keys) != count):
            raise AnalysisError('PREPARED_TARGETS_INVALID', '本体返回的目标目录计数不一致。')
        yield step, form, context, observation


def summaries(capture):
    """给模型短选择器和候选信息；目标坐标保留在完整回执中。"""
    result = []
    for step, form, context, observation in prepared_forms(capture):
        preparation = form['preparation']
        selector = {'captureRef': capture['captureRef'], 'stepId': step,
                    'observationId': observation['observationId'], 'preparedTargets': True, 'role': 'PRIMARY'}
        grain = _confirmed_grain(capture, form, context)
        if grain:
            selector['grain'] = grain
        summary = {key: deepcopy(value) for key, value in preparation.items() if key != 'targetKeys'}
        summary.update(stepId=step, observationId=observation['observationId'],
                       formulaRequested=bool(form.get('formulaGraph')),
                       formulaComplete=(form.get('formulaGraph') or {}).get('complete'),
                       formulaIssues=(form.get('formulaGraph') or {}).get('issues', []))
        if preparation.get('targetKeysComplete') is True and preparation['targetCount']:
            summary['selection'] = selector
            selected_keys = _returned_roots(capture, form, context)
            summary['selectedTargetCount'] = len(selected_keys)
            # 仅呈现少量目标候选的差异，不把公式依赖或大网格重新搬进模型上下文。
            dimensions = preparation.get('varyingDimensions', [])
            if dimensions and len(selected_keys) <= 12:
                from .grid_files import captured_cells
                keys = set(selected_keys)
                summary['candidates'] = [{'targetDimensions': {key: cell.get('dimensions', {})[key]
                                              for key in dimensions if key in cell.get('dimensions', {})},
                                          'headers': cell.get('headers', [])}
                                         for cell in captured_cells(capture, form) if cell.get('key') in keys]
        result.append(summary)
    return result


def _returned_roots(capture, form, context):
    """Match the form's root series to the periods selected by the budget service."""
    keys = form['preparation']['targetKeys']
    if capture.get('originalToolName') != 'execute_budget_query' or len(keys) <= 1:
        return keys
    from .adapters.budget_v2 import receipt_from_capture
    from .budget_period_selection import contains
    from .grid_files import captured_cells

    def series(measure, dimensions):
        return measure, tuple(sorted((k, v) for k, v in dimensions.items() if k != 'DATATIME'))

    periods = {}
    for result in receipt_from_capture(capture).get('data', {}).get('resultSets', []):
        native = result.get('context', {})
        if native.get('target') != context.get('target') or native.get('period') != context.get('period'):
            continue
        rows = {row['factId']: row for row in result.get('rows', [])}
        for group in (native.get('dataPeriodSelection') or {}).get('groups', []):
            ids = group.get('selectedFactIds', [])
            if not ids or not all(ref in rows for ref in ids):
                continue
            for ref in ids:
                row = rows[ref]
                dims = row['dimensions']
                period = dims.get('DATATIME')
                if period in group.get('selectedPeriods', []) and contains(group.get('requestedPeriod'), period):
                    identity = series(row['measureCode'], dims)
                    periods.setdefault(identity, set()).add(period)
    if not periods:
        return keys
    key_set, excluded = set(keys), set()
    for cell in captured_cells(capture, form):
        if cell.get('key') not in key_set:
            continue
        dims = {**context.get('effectiveDimensions', {}), **cell.get('dimensions', {})}
        period = dims.get('DATATIME')
        selected = periods.get(series(cell.get('measureCode'), dims))
        if selected and period not in selected:
            excluded.add(cell['key'])
    return [key for key in keys if key not in excluded]


def _confirmed_grain(capture, form, context, requested=None, source_catalog=()):
    """Use the executed dimension scope, or resolve names against its own catalog."""
    if capture.get('originalToolName') != 'execute_budget_query':
        return requested
    from .adapters.budget_v2 import receipt_from_capture
    from .grid_files import captured_cells
    data = receipt_from_capture(capture).get('data', {})
    keys = set(form['preparation']['targetKeys'])
    roots = [cell for cell in captured_cells(capture, form) if cell.get('key') in keys]
    if not roots:
        return requested
    coordinates = [{**context.get('effectiveDimensions', {}), **cell.get('dimensions', {})} for cell in roots]
    available = set.intersection(*(set(row) for row in coordinates))
    source_codes = catalog_model_codes({cell['modelCode'] for cell in roots if isinstance(cell.get('modelCode'), str)})
    aliases = {code: {code} for code in available}
    for entry in data.get('dimensionCatalog') or source_catalog:
        code, model = entry.get('dimCode'), entry.get('modelCode')
        if code not in available or not model or model not in source_codes:
            continue
        for name in [entry.get('label'), *entry.get('names', [])]:
            if isinstance(name, str) and name:
                aliases.setdefault(name, set()).add(code)
    if requested is not None:
        if not isinstance(requested, list) or not requested or any(not isinstance(name, str) or not name for name in requested):
            raise AnalysisError('INVALID_GRAIN', '分析粒度使用非空维度名称数组。')
        result = []
        for name in requested:
            codes = {name} if name in available else aliases.get(name, set())
            if len(codes) != 1:
                raise AnalysisError('ANALYSIS_GRAIN_UNRESOLVED', '分析维度名称未在当前目标中唯一确认。',
                                    {'dimension': name, 'candidates': sorted(codes), 'availableDimensions': sorted(available)})
            result.append(next(iter(codes)))
        if len(set(result)) != len(result):
            raise AnalysisError('INVALID_GRAIN', '分析粒度不能重复指定同一维度。')
        return result
    binding = context.get('target', {}).get('formBindingKey')
    scopes = [item for item in data.get('scopeResolution', [])
              if item.get('status') == 'RESOLVED' and item.get('binding') == binding]
    # A source-confirmed range identifies subjects even when only one value matched
    # the predicate. Fixed scenario/currency values do not become subject dimensions.
    ranged = {item['dimCode'] for item in scopes if item.get('dimCode') in available
              and (any((item.get('condition') or {}).get(key) for key in ('all', 'hierarchy', 'where'))
                   or len((item.get('condition') or {}).get('values', [])) > 1)}
    return sorted(ranged) or None


def _selection_catalog(originals, capture, receipt, binding):
    """Recover labels for a prepared cell from the specific committed facts it reopens."""
    from .actions import source_identity
    from .adapters.budget_v2 import data_context
    source = ((receipt.get('data') or {}).get('resolution') or {}).get('sourceSelection') or {}
    boundary = data_context(receipt.get('context'))
    ids = set(source.get('factIds') or [])
    if not ids or not binding or not boundary.get('sourceId') or not boundary.get('snapshotId'):
        return ()
    for prior_capture, prior in originals.get(source.get('executionId'), ()):
        if (source_identity(prior_capture) != source_identity(capture)
                or data_context(prior.get('context')) != boundary):
            continue
        for result in prior['data'].get('resultSets', []):
            if (result.get('resultSetId') == source.get('resultSetId')
                    and result.get('context', {}).get('target', {}).get('formBindingKey') == binding
                    and ids <= {row.get('factId') for row in result.get('rows', [])}):
                return prior['data']['dimensionCatalog']
    return ()


def normalize_prepared_grains(captures, selections, scope):
    from .adapters.budget_v2 import receipt_from_capture
    result = deepcopy(selections)
    batch_fields = {}
    originals = None
    for item in result:
        capture = captures.get(item.get('captureRef'), {})
        if capture.get('originalToolName') != 'execute_budget_query':
            continue
        if item.get('batchId') and isinstance(item.get('grain'), list) and all(isinstance(k, str) for k in item['grain']):
            from .adapters import budget_batch
            ref = item['captureRef']
            if ref not in batch_fields:
                batch_fields[ref] = {(s['stepId'], s['batchId']): s for s in budget_batch.selectors(capture)}
            fields = batch_fields[ref].get((item.get('stepId'), item['batchId']), {})
            names = fields.get('dimensionLabels', {})
            for index, name in enumerate(item['grain']):
                if name in fields.get('memberDimensions', []):
                    continue
                codes = [code for code, label in names.items() if label == name]
                if len(codes) > 1:
                    raise AnalysisError('ANALYSIS_GRAIN_UNRESOLVED', '同一名称对应多个实际维度，请按本题选用维度标识。',
                                        {'dimension': name, 'candidates': codes, 'path': '/selections/grain'})
                if codes:
                    item['grain'][index] = codes[0]
            continue
        if not item.get('preparedTargets'):
            continue
        matches = [(form, context) for step, form, context, observation in prepared_forms(capture)
                   if step == item['stepId'] and (not item.get('observationId')
                       or item['observationId'] == observation['observationId'])]
        if len(matches) != 1:
            continue  # The normal selection validator reports missing/ambiguous observations.
        requested = item.get('grain')
        if requested is None and scope.get('memberDimension'):
            requested = [scope['memberDimension']]
        form, context = matches[0]
        prior_catalog = ()
        if requested:
            receipt = receipt_from_capture(capture)
            data = receipt.get('data') or {}
            if not data.get('dimensionCatalog') and (data.get('resolution') or {}).get('sourceSelection'):
                if originals is None:
                    originals = {}
                    for other in captures.values():
                        if other.get('originalToolName') == 'execute_budget_query':
                            try:
                                prior = receipt_from_capture(other)
                            except AnalysisError:
                                continue  # An unusable capture cannot supply authoritative field names.
                            if (prior.get('data') or {}).get('dimensionCatalog') and prior.get('executionId'):
                                originals.setdefault(prior['executionId'], []).append((other, prior))
                prior_catalog = _selection_catalog(originals, capture, receipt, context.get('target', {}).get('formBindingKey'))
        grain = _confirmed_grain(capture, form, context, requested, prior_catalog)
        if grain:
            item['grain'] = grain
    return result


def resolve(capture, selection):
    """按已确认维度选择本体目标；维度只约束目标，不误滤公式依赖。"""
    if selection.get('cellKeys') or selection.get('includeFormulaDependencies') is not None:
        raise AnalysisError('INVALID_PREPARED_SELECTION', 'preparedTargets 与 cellKeys/includeFormulaDependencies 二选一；依赖由本体准备状态确定。')
    matches = [(form, observation) for step, form, context, observation in prepared_forms(capture)
               if step == selection['stepId']
               and all(selection.get(key) is None or selection[key] == value for key, value in (
                   ('observationId', observation['observationId']),
                   ('bindingRef', context['target']['formBindingKey']), ('executionPeriod', context.get('period'))))]
    if len(matches) != 1:
        raise AnalysisError('PREPARED_TARGETS_AMBIGUOUS', '选择器必须指向唯一的本体目标目录。')
    form, observation = matches[0]
    preparation = form['preparation']
    if preparation.get('targetKeysComplete') is not True or not preparation['targetCount']:
        raise AnalysisError('PREPARED_TARGETS_INCOMPLETE', '目标目录为空或超出容量，请在原观察中进一步限定已确认条件。')
    from .grid_files import captured_cells
    keys = set(preparation['targetKeys'])
    targets = {cell.get('key'): cell for cell in captured_cells(capture, form) if cell.get('key') in keys}
    if set(targets) != keys:
        raise AnalysisError('PREPARED_TARGETS_INCOMPLETE', '目标目录对应的原始单元格未完整捕获。')
    dimensions = selection.get('targetDimensions', {})
    if not isinstance(dimensions, dict) or any(not isinstance(key, str) or not key or not isinstance(value, str) or not value
                                               for key, value in dimensions.items()):
        raise AnalysisError('INVALID_PREPARED_SELECTION', 'targetDimensions 使用已确认的维度标识和值，不接受名称或空值。')
    context = form['runtime']['context']
    roots = preparation['targetKeys'] if 'DATATIME' in dimensions else _returned_roots(capture, form, context)
    selected = [key for key in roots
                if all({**context.get('effectiveDimensions', {}), **targets[key].get('dimensions', {})}.get(dim) == value
                       for dim, value in dimensions.items())]
    if not selected:
        raise AnalysisError('PREPARED_TARGET_NOT_FOUND', '已确认条件未命中本体目标；保留原候选，不扩大范围或选择首格。',
                            {'targetDimensions': dimensions, 'targetCount': preparation['targetCount']})
    current = deepcopy(selection)
    current.pop('preparedTargets')
    current.pop('targetDimensions', None)
    current.setdefault('role', 'PRIMARY')
    current.update(cellKeys=selected, observationId=observation['observationId'],
                   includeFormulaDependencies=bool(form.get('formulaGraph')))
    return current


def plan_formula_targets(state, targets, facts):
    """Automatic formula checks use the actual months requested for a monthly plan."""
    window = state.get('allocationHistory') or {}
    periods = set(window.get('periods') or [])
    if not periods or any(o.get('capability') == 'DATA_COMPOSITION' for o in state.get('objectives', [])):
        return set(targets)
    years = {p[:4] for p in periods}
    excluded = set()
    for fact in facts:
        dims = fact.get('dimensions') or {}
        period = dims.get('DATATIME') or ''
        if (dims.get('MD_SCENE') == 'ACTUAL' and period[4:5] == 'Y'
                and period[:4] in years and period not in periods):
            excluded.add(fact['factId'])
    return set(targets) - excluded


def formula_work(targets, facts, derived):
    """默认工作项由真实目标和已执行结果生成；不让模型重复维护同一套引用。"""
    available = {fact['factId'] for fact in facts}
    targets = sorted(set(targets) & available)
    if not targets:
        return []
    refs = [value['derivedId'] for value in derived if value.get('operator') == 'FORMULA_CHECK'
            and set(value.get('inputRefs', [])) & set(targets)]
    return [{'taskId': 'prepared_values', 'title': '已定位目标的来源值', 'kind': 'VALUES', 'refs': targets},
            {'taskId': 'prepared_formulas', 'title': '目标的表内公式构成', 'kind': 'COMPUTATION',
             'operator': 'FORMULA_CHECK', 'requiredEvidence': 'FORMULAS', 'targetRefs': targets, 'refs': refs}]


def _excluded_prepared_cells(capture):
    if capture.get('originalToolName') == 'execute_budget_query':
        for step, form, context, observation in prepared_forms(capture):
            selected = set(_returned_roots(capture, form, context))
            for key in form['preparation']['targetKeys']:
                if key not in selected:
                    yield step, observation['observationId'], key


def _frozen_period_rows(base, group, goal, captures):
    """Translate the original input selection into native fact IDs for the requested data period."""
    from .adapters.budget_v2 import receipt_from_capture
    from .query_lineage import selected_business_rows
    from .period_trends import period_code
    native, period_rows = set(), set()
    for selection in base.get('plan', {}).get('selections', ()):
        if (selection.get('inputRef') != group['inputRef'] or selection.get('inputPurpose') == 'FORMULA'
                or (selection.get('sourceRef'), selection.get('role')) != (group['sourceRef'], group['role'])):
            continue
        capture = (captures or {}).get(selection.get('captureRef'))
        if not capture or capture.get('originalToolName') != 'execute_budget_query':
            continue
        for _, rows in selected_business_rows(receipt_from_capture(capture), selection):
            for row in rows:
                native.add(row['factId'])
                period = row.get('dataPeriod') or (row.get('dimensions') or {}).get('DATATIME')
                if period_code(period) == goal['dataPeriod']:
                    period_rows.add(row['factId'])
    return native, period_rows


def _frozen_groups_refined(base, goals, captures):
    """An investigation can choose detail rows after comparing its frozen primary and reference series."""
    groups = (base.get('scope') or {}).get('inputGroups', ())
    selected_groups = set()
    narrowed = False
    for goal in goals:
        key = (goal.get('sourceRef'), goal.get('role'))
        matches = [g for g in groups if (g.get('sourceRef'), g.get('role')) == key]
        if not all(key) or not goal.get('dataPeriod') or len(matches) != 1:
            return False
        group = matches[0]
        before, after = set(group.get('factRefs', ())), set(goal.get('factRefs', ()))
        if not group.get('complete') or not after:
            return False
        if not after <= before:
            # Prepared objectives use native receipt IDs. A frozen report may
            # identify the same rows by its own analysis fact IDs.
            native, period_rows = _frozen_period_rows(base, group, goal, captures)
            if not after <= period_rows:
                return False
            before = native
        selected_groups.add(group['inputRef'])
        narrowed |= after < before
    return narrowed and all(g['inputRef'] in selected_groups for g in groups if g.get('formulaFactRefs'))


def _composition_rows_refined(base, prepared, captures=None):
    """A previously broad objective can select concrete rows from the same confirmed source."""
    previous_objectives = (base.get('computationIntent') or {}).get('objectives', ())
    prior = [g for g in previous_objectives if g.get('capability') == 'DATA_COMPOSITION']
    current = {g['objectiveRef']: g for g in (prepared or ()) if g.get('capability') == 'DATA_COMPOSITION'}
    if not prior and current:
        return _frozen_groups_refined(base, current.values(), captures)
    narrowed = False
    for old in prior:
        new = current.get(old.get('objectiveRef'))
        if (not new or not old.get('sourceRef') or new.get('sourceRef') != old['sourceRef']
                or new.get('role') != old.get('role') or old.get('dataPeriod') not in (None, new.get('dataPeriod'))):
            return False
        before, after = set(old.get('factRefs', ())), set(new.get('factRefs', ()))
        if before and (not after or not after <= before):
            return False
        if after and before != after:
            narrowed = True
    return narrowed


def scoped_preparation_base(base, roots, work_plan, captures, prepared_objectives=None):
    """Refresh generated checks for a verified row refinement or application-excluded targets."""
    plan = base['plan']
    automatic = set(plan.get('preparedWorkIds', []))
    explicit = {t['taskId'] for t in (work_plan or []) if isinstance(t, dict) and 'taskId' in t}
    explicit.update(t['taskId'] for t in base.get('workRefs', []))
    replaceable = automatic - explicit
    old_roots = {ref for task in plan.get('workPlan', []) if task['taskId'] in replaceable
                 and task.get('operator') == 'FORMULA_CHECK' for ref in task.get('targetRefs', [])}
    if not roots or not old_roots:
        return base
    obsolete = old_roots - set(roots)
    if not obsolete:
        return base
    if not _composition_rows_refined(base, prepared_objectives, captures):
        if not set(roots) < old_roots:
            return base
        # Without verified objective rows, the application must explicitly exclude each retired cell.
        old_cells = {(ref, fact.get('stepId'), fact.get('observationId'), fact.get('cellKey')): fact['factId']
                     for fact in base['facts'] if fact['factId'] in obsolete for ref in fact.get('captureRefs', [])}
        confirmed = set()
        for ref in {position[0] for position in old_cells}:
            for position in _excluded_prepared_cells(captures.get(ref, {})):
                fact_ref = old_cells.get((ref, *position))
                if fact_ref:
                    confirmed.add(fact_ref)
        if confirmed != obsolete:
            return base
    checks = {op['id'] for op in plan.get('operations', []) if op['id'] in plan.get('preparedOperationIds', [])
              and op.get('operator') == 'FORMULA_CHECK' and set(op.get('inputRefs', [])) <= obsolete}
    trimmed = {**plan, 'workPlan': [task for task in plan['workPlan'] if task['taskId'] not in replaceable],
               'preparedWorkIds': sorted(automatic - replaceable)}
    return {**base, 'plan': trimmed, 'supersededPreparedChecks': checks,
            'unresolvedItems': [i for i in base.get('unresolvedItems', []) if i.get('taskId') not in replaceable]}


def bind_formula_work(tasks, root_ids, derived, links):
    """显式计划可用同一批量主体的事实引用。只补已经计算的、与该任务目标相符的结果。"""
    checks = {}
    for value in derived:
        if value.get('operator') == 'FORMULA_CHECK' and len(value.get('inputRefs', [])) == 1:
            checks.setdefault(value['inputRefs'][0], []).append(value['derivedId'])
    for task in tasks:
        original = task.get('targetRefs')
        if task.get('kind') != 'COMPUTATION' or task.get('operator') != 'FORMULA_CHECK' or not isinstance(original, list) or not original:
            continue
        if any(not isinstance(ref, str) for ref in original) or len(original) != len(set(original)):
            continue
        targets = [links.get(ref, ref) for ref in original]
        if not all(ref in root_ids and ref in checks for ref in targets) or len(targets) != len(set(targets)):
            continue
        task['targetRefs'] = targets
        if task.get('refs', []) == [] and all(len(checks[ref]) == 1 for ref in targets):
            task['refs'] = [checks[ref][0] for ref in targets]


def infer_selections(service, captures, scope, declared=()):
    """只在提交的回执能唯一确定选用范围时省略 selections。"""
    from .adapters import budget_batch
    from .adapters.budget_v2 import receipt_from_capture
    from .followup_scope import _selectors
    turn = service.turn
    inherited = _selectors(turn) if turn is not None else []
    if scope.get('referenceMembers'):
        raise AnalysisError('PREPARATION_NEEDS_SELECTION', '对照输入需要用 selections 指定实际来源和用途。')
    if turn and not declared and not inherited:
        from .allocation_material import named_operand_selections
        selected = named_operand_selections(service, captures, scope)
        if selected:
            return selected
    chosen, batches, form_steps, observed_steps, empty = [], [], set(), set(), []
    declared_inputs = {(record['selection']['captureRef'], record['selection']['stepId'], record['selection']['observationId'])
                       for record in declared if 'observationId' in record.get('selection', {})}
    form_contexts = {}
    for ref, capture in captures.items():
        if service.sources.for_capture(capture).adapter_id != 'budget-v2':
            raise AnalysisError('PREPARATION_NEEDS_SELECTION', '该来源请使用它返回的显式选择器。')
        receipt = receipt_from_capture(capture)
        from .empty_sources import candidates as empty_candidates
        empty.extend({key: value for key, value in item.items() if key not in ('candidateRef', 'rowCount', 'grain')}
                     for item in empty_candidates(capture, receipt))
        for item in budget_batch.selectors(capture):
            prior = [selection for selection in inherited if selection.get('captureRef') == ref
                     and selection.get('stepId') == item['stepId'] and selection.get('batchId') == item['batchId']]
            if len(prior) == 1:
                batches.append({**deepcopy(prior[0]), 'role': prior[0].get('role', 'PRIMARY')})
            elif item['disposition'] == 'SUCCEEDED' and len(item['columnNames']) == 1 and not prior:
                batches.append({key: item[key] for key in ('captureRef', 'stepId', 'batchId', 'columnNames', 'rowIndices', 'selectionReason')
                                if key in item} | {'role': 'PRIMARY'})
            else:
                details = {'selectionRead': {'section': 'selectors', 'captureRef': ref}}
                option = budget_batch.whole_metric_selection(item, 'PRIMARY')
                if not prior and option:
                    details['ifUsingAllReturnedMetricsInThisTable'] = option
                raise AnalysisError('PREPARATION_NEEDS_SELECTION',
                    '请选择本表要分析的指标或已有子集。若要本表全部返回指标和行，可直接采用返回的选区。', details)
        # 一个计划有多个对象时逐分支核对到达情况；不同计划允许使用相同的 stepId。
        from .models import digest
        plan = capture['request'].get('plan') or {}
        identity = digest([receipt.get('context'), receipt.get('querySessionId'), plan])
        for step in plan.get('steps', []):
            if step.get('operation') == 'FORM_VIEW_QUERY':
                form_steps.add((identity, step['id']))
        for step, form, context, observation in prepared_forms(capture):
            observed_steps.add((identity, step))
            position = (ref, step, observation['observationId'])
            if position in declared_inputs:
                continue
            preparation = form['preparation']
            if form.get('file') and not form.get('formulaGraph'):
                raise AnalysisError('PREPARATION_FILE_INPUT', '这是供扫描的网格文件，请按已确认条件读取 gridInputs。', {'section': 'gridFiles', 'captureRef': ref})
            roots = _returned_roots(capture, form, context)
            if (observation.get('entryType') != 'INPUT_VO' or not preparation.get('targetKeysComplete')
                    or len(roots) != 1):
                raise AnalysisError('PREPARATION_NEEDS_SELECTION', '多个目标或目录未齐，请只补已确认的区别条件。', {
                    'varyingDimensions': preparation.get('varyingDimensions', []), 'targetCount': preparation['targetCount'],
                    'read': {'section': 'materials', 'captureRef': ref}})
            selected = {'captureRef': ref, 'stepId': step, 'observationId': observation['observationId'],
                        'preparedTargets': True, 'role': 'PRIMARY'}
            grain = _confirmed_grain(capture, form, context)
            if grain:
                selected['grain'] = grain
            chosen.append(selected)
            form_contexts[position] = context, form, roots[0]
    missing = sorted(step for plan_id, step in form_steps - observed_steps)
    if missing:
        raise AnalysisError('PREPARATION_INCOMPLETE', '以下预期表展开尚无可用准备目录。', {'missingSteps': missing})
    if len(batches) > 1 or (batches and chosen and not (turn and needs_formulas(turn.state))):
        raise AnalysisError('PREPARATION_NEEDS_SELECTION', '多个数据来源的主体或对照用途需要明确。', {'section': 'selectors'})
    if batches and chosen:
        from .batch_scope import selected_tables
        from .budget_preparation import metric_target, form_selector
        selection, table, _, columns, rows = next(selected_tables(captures, batches))
        batch_capture = captures[selection['captureRef']]
        receipt = receipt_from_capture(batch_capture)
        metrics = [metric for metric in table['metrics'] if metric['name'] in columns]
        grain = {column['name']: index for index, column in enumerate(table['data']['columns'])
                 if table['columnRoles'][column['name']]['kind'] == 'DIMENSION'}
        if len(metrics) != 1 or not grain or table['data'].get('aggregationSummary'):
            raise AnalysisError('PREPARATION_NEEDS_SELECTION', '这些输入的业务粒度和用途需要显式选择。')
        source_rows = table['data']['rows']
        population = {tuple(source_rows[index][i] for i in grain.values()) for index in (rows if rows is not None else range(len(source_rows)))}
        for item in chosen:
            context, form, root_key = form_contexts[item['captureRef'], item['stepId'], item['observationId']]
            capture = captures[item['captureRef']]
            from .grid_files import captured_cells
            root = next((cell for cell in captured_cells(capture, form) if cell.get('key') == root_key), None)
            if root is None:
                raise AnalysisError('PREPARATION_NEEDS_SELECTION', '无法从本次观察读取已选目标单元格。')
            coordinates = {**context['effectiveDimensions'], **(root.get('dimensions') or {})}
            subject = {key: coordinates.get(key) for key in grain}
            verified = form_selector(capture, receipt_from_capture(capture), metric_target(batch_capture, receipt, metrics[0], subject))
            if (tuple(subject.values()) not in population or not verified or verified['observationId'] != item['observationId']
                    or verified['stepId'] != item['stepId'] or verified.get('cellKeys', [root_key]) != [root_key]):
                raise AnalysisError('PREPARATION_NEEDS_SELECTION', '此表展开不能证明对应所选总体的实际成员与同一指标。')
            item['grain'] = selection.get('grain', list(grain))
    elif chosen and not scope.get('memberDimension') and not all(item.get('grain') for item in chosen):
        raise AnalysisError('PREPARATION_NEEDS_SELECTION', '请按已确认的分析对象提供 scope.memberDimension 或显式 grain。')
    if empty and (len(empty) > 1 or chosen or batches):
        raise AnalysisError('PREPARATION_NEEDS_SELECTION', '存在多个来源，请选择本次实际需要的来源；空结果也是有效来源。', {'section': 'sources'})
    if not chosen and not batches and not declared_inputs and not empty:
        raise AnalysisError('PREPARATION_INCOMPLETE', '所选回执没有准备完成的数据目标。')
    return batches + chosen + empty

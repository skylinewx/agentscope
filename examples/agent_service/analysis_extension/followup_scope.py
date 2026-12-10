"""从已交付的来源范围承接追问；不靠业务关键词猜测用户是否换题。"""
from copy import copy, deepcopy
from datetime import date
from itertools import product
from math import prod
import re

from .models import AnalysisError, digest
from .receipt_reads import receipt_read_scope


INTENT_FIELDS = ('metric', 'task', 'form', 'period', 'formExecutionYear', 'scenario', 'population', 'grouping',
                 'order', 'analysisFocus', 'referencePopulation')
# 意图与变化字段共用同一契约；分组、排序变化不解除主体或时期边界。
CHANGE_FIELDS = INTENT_FIELDS


def declare_context(state, context):
    """模型解释语义，宿主校验声明依据；原话的语义仍交由已有审查核对。"""
    inherited = bool(state.get('inheritedScope') or state.get('previousQueryIntent'))
    result = deepcopy(context if context is not None else state.get('followupContext') or
                      {'mode': 'CONTINUE' if inherited else 'NEW'})
    changes = result.get('changedFields', []) if isinstance(result, dict) else None
    if (not isinstance(result, dict) or set(result) - {'mode', 'changedFields', 'changedDimensions', 'userQuote', 'contextRefs'}
            or result.get('mode') not in ('CONTINUE', 'NEW', 'SYNTHESIZE')
            or not isinstance(changes, list) or any(field not in CHANGE_FIELDS for field in changes)
            or len(changes) != len(set(changes))):
        raise AnalysisError('INVALID_FOLLOWUP_CONTEXT', 'context 使用 CONTINUE、NEW 或 SYNTHESIZE；条件修改使用 intent 或 scopeEdits。')
    dimensions = result.get('changedDimensions', [])
    if not isinstance(dimensions, list) or len(dimensions) > 32 or any(not isinstance(value, str) or not value.strip() for value in dimensions):
        raise AnalysisError('INVALID_FOLLOWUP_CONTEXT', '范围变化记录无效；使用 scopeEdits 声明实际业务维度及选择器。')
    if inherited and (result['mode'] != 'CONTINUE' or changes or dimensions):
        quote = result.get('userQuote')
        if not isinstance(quote, str) or not quote.strip() or quote not in state.get('request', ''):
            raise AnalysisError('FOLLOWUP_CHANGE_BASIS_REQUIRED', '换题、综合多轮或改变既定范围时，宿主必须保留本轮用户原话作为依据。')
    return result


def _changes(turn):
    from .dimension_scopes import changed_fields
    return changed_fields(turn.state)


def regroup_subject(turn):
    """Return the preceding delivered population when the user regroups those data."""
    from .conversation_context import immediate_result
    ref = immediate_result(turn.state, regroup_only=True)
    if not ref:
        return []
    record = next(record for record in reversed(turn.state['businessContexts']) if record['contextRef'] == ref)
    return [s for s in (record.get('subjectScope') or {}).get('selections', [])
            if s.get('batchId') and s.get('role', 'PRIMARY') == 'PRIMARY']


def validate_regroup_references(turn, references, anchors):
    """An old grouped amount may be reused only if its receipt covers the full selected population."""
    if not anchors:
        return
    references = {(s['captureRef'], s['stepId']) for s in references
                  if s.get('batchId') and s.get('role') == 'REFERENCE'}
    original_refs = {s['captureRef'] for s in anchors}
    for ref, step in references:
        if ref in original_refs:
            continue
        grouped = turn.service.store.get_capture(turn.service.owner, ref)
        if grouped.get('originalToolName') != 'execute_budget_query' or not grouped.get('request', {}).get('groupBy'):
            continue
        query = _query(grouped, step)
        if not (query.get('aggregation') or {}).get('groupBy'):
            continue
        if any(_same_source(original, grouped) and
               _grouped_selected_members(original, selected, table, rows, grouped, query, entire_selection=True)
               for selected, original, table, rows in _inherited_tables(turn, anchors)):
            continue
        from .source_views import register_selections
        refs = [item['sourceRef'] for item in register_selections(turn, anchors)]
        raise AnalysisError('FOLLOWUP_CONTEXT_MISMATCH',
                            '这份分组回执没有覆盖上一问的完整成员。请用上一问的成员按本轮指定属性重新分组。',
                            {'requiresSourceQuery':True, 'candidates':[{'kind':'MEMBERS','sourceRef':r} for r in refs]})


def _selectors(turn):
    if turn.state.get('adoptedInputs'):
        return [deepcopy(item['selection']) for item in turn.state['adoptedInputs'] if item['role'] == 'PRIMARY']
    context = turn.state.get('followupContext', {})
    if context.get('mode', 'CONTINUE') != 'CONTINUE':
        return []
    return [item for item in turn.state.get('selectedResultScope', turn.state.get('inheritedScope', {})).get('selections', [])
            if item.get('role', 'PRIMARY') == 'PRIMARY']


def _scope_identity(turn):
    scope = turn.state.get('selectedResultScope') or turn.state.get('inheritedScope') or {}
    return {key: scope[key] for key in ('scopeRef', 'inputSetVersion') if scope.get(key)}


def _tables(turn, selectors):
    """范围只引用当前所有者可读的原回执，状态中不复制大表。"""
    from .batch_scope import selected_tables
    captures = {ref: turn.service.store.get_capture(turn.service.owner, ref)
                for ref in dict.fromkeys(item['captureRef'] for item in selectors)}
    return [(selection, captures[selection['captureRef']], table, rows)
            for selection, table, _, _, rows in selected_tables(captures, selectors)]


def _inherited_tables(turn, selectors):
    """历史回执过期不阻断新题；明确报告证据缺失，由已有意图和审查恢复范围。"""
    try:
        return _tables(turn, selectors)
    except AnalysisError as error:
        if error.code != 'NOT_FOUND':
            raise
        turn.state['inheritedScopeUnavailable'] = {'code': error.code,
            'message': '上一轮范围回执已不可读取。按 previousIntent 和用户上下文恢复条件后查询，不能假称已验证旧范围。'}
        return []


def _query(capture, step_id):
    from .adapters.budget_v2 import _step_request
    step, _ = _step_request(capture, step_id)
    return step.get('batchQuery', {})


def _bindings(capture, step_id):
    from .adapters.budget_v2 import _step_request, _bindings as bindings, receipt_from_capture
    step, steps = _step_request(capture, step_id)
    results = receipt_from_capture(capture).get('data', {}).get('stepResults', []) if capture.get('response') else ()
    result = bindings(step, steps, results=results)
    result.update(metric['bindingRef'] for metric in step.get('batchQuery', {}).get('metrics', []) if metric.get('bindingRef'))
    return result


def _same_source(left, right):
    from .actions import source_identity
    return source_identity(left) == source_identity(right)


def _and(previous, proposed):
    """保留原筛选的布尔结构；新条件作为整体与旧条件求交。"""
    if not proposed or previous == proposed:
        return deepcopy(previous)
    if isinstance(proposed, dict) and proposed.get('op') == 'AND' and previous in proposed.get('children', []):
        return deepcopy(proposed)
    return {'op': 'AND', 'children': [deepcopy(previous), deepcopy(proposed)]}


def _includes(proposed, required):
    """只证明明确包含的旧条件，不实现不可靠的通用布尔表达式求解。"""
    return (proposed == required or isinstance(proposed, dict) and proposed.get('op') == 'AND'
            and any(_includes(child, required) for child in proposed.get('children', [])))


def _condition(previous, proposed):
    if proposed is None:
        return deepcopy(previous)
    result = deepcopy(proposed)
    selectors = ('all', 'values', 'periodRequest', 'hierarchy', 'where')
    if not any(key in proposed for key in selectors):
        return {**deepcopy(previous), **result}
    # 明确的不同范围保留原请求，供比较用途使用；构建 PRIMARY 时再核对范围。
    # values/all/periodRequest 与谓词互斥，不能为了继承生成预算接口不接受的报文。
    if any(key in proposed for key in ('all', 'values', 'periodRequest')) or any(key in previous for key in ('values', 'periodRequest')):
        return result
    old_hierarchy, new_hierarchy = previous.get('hierarchy', {}), proposed.get('hierarchy', {})
    if any(new_hierarchy[key] != old_hierarchy[key] for key in old_hierarchy.keys() & new_hierarchy.keys()):
        return result
    for key, value in previous.items():
        if key == 'where':
            result[key] = _and(value, result.get(key))
        elif key == 'hierarchy' and isinstance(result.get(key), dict):
            result[key] = {**deepcopy(value), **result[key]}
        elif key not in result and key != 'all':
            result[key] = deepcopy(value)
    return result


def _metric_period(previous_metrics, metric):
    """按绑定及定位语义继承时期；别名和数组位置都不是指标身份。"""
    selection = metric.get('selection', {})
    identity = {key: value for key, value in selection.items() if key != 'periodCode'}
    same_binding = [old for old in previous_metrics
                    if old.get('bindingRef') == metric.get('bindingRef')]
    matches = [old for old in same_binding if identity == {
        key: value for key, value in old.get('selection', {}).items() if key != 'periodCode'}]
    # 未知新指标只可继承同一绑定内明确共同的时期，不能跨绑定借值。
    candidates = matches or same_binding
    periods = {old.get('selection', {}).get('periodCode') for old in candidates}
    if len(periods) == 1 and None not in periods and '' not in periods:
        return next(iter(periods))
    return None


def _inherit_query(previous, proposed, changes, period_dimensions=()):
    result = deepcopy(proposed)
    conditions = {item['dimCode']: item for item in result.get('batchDimensions', [])}
    for old in previous.get('batchDimensions', []):
        changed = 'period' if old['dimCode'] in period_dimensions else 'population'
        if changed not in changes:
            conditions[old['dimCode']] = _condition(old, conditions.get(old['dimCode']))
    if conditions:
        result['batchDimensions'] = list(conditions.values())
    if 'population' not in changes:
        # 指标改变后旧值筛选不能套到新指标上；成员边界仍由原始结果行检查。
        if 'metric' not in changes and previous.get('metrics') == proposed.get('metrics'):
            if previous.get('resultWhere'):
                result['resultWhere'] = _and(previous['resultWhere'], result.get('resultWhere'))
            if previous.get('having') and previous.get('aggregation') == proposed.get('aggregation'):
                result['having'] = _and(previous['having'], result.get('having'))
    if not {'period', 'task'} & changes:
        if 'periodRequest' not in result and 'periodRequest' in previous:
            result['periodRequest'] = deepcopy(previous['periodRequest'])
        for metric in result.get('metrics', []):
            if 'periodCode' in metric.get('selection', {}):
                continue
            period = _metric_period(previous.get('metrics', []), metric)
            if period is not None:
                metric.setdefault('selection', {})['periodCode'] = period
    return result


def _single_annual_code(period_request):
    if not isinstance(period_request, dict) or period_request.get('kind') != 'PERIOD':
        return None
    start = period_request.get('start') or {}
    from .budget_period_selection import type_code
    if not isinstance(start, dict) or type_code(start.get('type')) != 'N':
        return None
    if type(start.get('year')) is int:
        return f"{start['year']:04d}N0001"
    if isinstance(start.get('date'), str):
        try:
            return f"{date.fromisoformat(start['date']).year:04d}N0001"
        except ValueError:
            pass
    return None


def _apply_form_year(request, year):
    """限定年度表内查询：数据加载时期与批量结果的实际数据时期各自约束，实际维值由预算展开核对。"""
    expected = year + 'N0001'
    result = deepcopy(request)
    for step in result.get('plan', {}).get('steps', []):
        batch = step.get('batchQuery') or {}
        selections = [metric['selection'] for metric in batch.get('metrics', [])
                      if isinstance(metric, dict) and isinstance(metric.get('selection'), dict)]
        if isinstance(step.get('formQuery'), dict):
            selections.append(step['formQuery'])
        axis = next((dim for dim in batch.get('batchDimensions', []) if dim.get('dimCode') == 'DATATIME'), None)
        data_period = None
        if axis is not None:
            values = axis.get('values', [])
            data_period = values[0] if isinstance(values, list) and len(values) == 1 else _single_annual_code(axis.get('periodRequest'))
            if not data_period:
                raise AnalysisError('FORM_GRID_PERIOD_SCOPE',
                    f'用户限定了 {year} 年度表内的值。请用 FORM_VIEW_QUERY 在同一张表中读取各数据期；批量取数时按已确认的格内时期分别查询。')
        for selection in selections:
            code = selection.get('periodCode')
            dimension = (selection.get('dimensions') or {}).get('DATATIME')
            structured = selection.get('periodRequest')
            if (any(value is not None and value != expected for value in (code, dimension))
                    or (structured is not None and _single_annual_code(structured) != expected)
                    or selection.get('periodText')):
                raise AnalysisError('FORM_EXECUTION_PERIOD_CONFLICT',
                    f'本轮已将数据加载时期限定为 {year} 年。请按该年度加载，再按单元格的实际数据时期筛选。')
            if code is None and dimension is None and structured is None:
                selection['periodCode'] = expected
            if data_period is not None:
                target = selection.setdefault('targetDimensions', {})
                if target.get('DATATIME', data_period) != data_period:
                    raise AnalysisError('FORM_GRID_PERIOD_SCOPE', '批量数据期与所选格的数据期不同，请使用该年度的展开结果。')
                target['DATATIME'] = data_period
    return result


def prepare_request(turn, origin, request, *, host_prepared=False, comparison_read=False):
    from .execution_policy import check_query
    if origin.get('originalToolName') != 'execute_budget_query':
        check_query(turn, origin, request)
    if origin.get('originalToolName') == 'execute_budget_query':
        if 'sourceSelection' in request:
            raise AnalysisError('QUERY_CONTRACT_CHANGED', '采用结果使用 basis.kind 与真实 sourceRef；执行和事实凭据由宿主绑定。')
        from .dimension_scopes import recover_metric_proof
        recover_metric_proof(turn)
        # Validate the whole request before installing derived scope/evidence state.
        original_turn = turn
        turn = copy(turn)
        turn.state = deepcopy(original_turn.state)
        request = deepcopy(request)
        if comparison_read:
            from .query_comparison import apply_item_intent
            apply_item_intent(turn.state, request)
        if turn.state.get('request'):
            request['question'] = turn.state['request']
        joint_composition = False
        if not host_prepared and not comparison_read and request.get('materialRole', 'PRIMARY') == 'PRIMARY':
            from .objectives import prepare_composition_query
            joint_composition = prepare_composition_query(turn.state, request)
        if not host_prepared and not comparison_read and request.get('materialRole', 'PRIMARY') == 'PRIMARY':
            from .source_views import bind_composition_scene
            bind_composition_scene(turn.state, request)
        # A native request has one time range. Mixing quoted ranges needs separate targets/requests.
        targets = (request.get('intentDraft') or {}).get('targets') or []
        if not host_prepared and targets:
            from .budget_period_selection import literal_month_range
            ranges = [literal_month_range(target.get('periodText'), request.get('question')) for target in targets]
            if all(ranges):
                if any(r != ranges[0] for r in ranges):
                    raise AnalysisError('COMPARISON_PERIOD_SCOPE_MISMATCH',
                        '这些目标指定了不同的月份范围。请用 comparison.items 按项登记时期，再用各自的结果比较。',
                        {'periods': [{'targetId': target.get('id'), 'periodText': target['periodText'],
                                      'periodRequest': interval} for target, interval in zip(targets, ranges)]})
                if not any((request.get('scope') or {}).get(k) for k in ('periodCode', 'periodRequest')):
                    request.setdefault('scope', {})['periodRequest'] = ranges[0]
        from .material_plan import query_purpose
        # Host retries carry a frozen request and bypass this model-input path.
        objective = None
        if not host_prepared:
            from .objectives import query_objective
            if comparison_read and 'objectiveRef' not in request:
                # Each validated comparison operand identifies its own lookup. A
                # chart or a subsequent calculation is not a competing source read.
                value_goals = [item for item in turn.state.get('objectives', [])
                               if item['capability'] == 'VALUES' and item.get('role') == 'PRIMARY'
                               and not item.get('membersFromObjective') and not item.get('sourceRef')]
                if len(value_goals) == 1:
                    objective = value_goals[0]
                elif any(goal.get('membersFromObjective') for goal in turn.state.get('objectives', [])):
                    objective = query_objective(turn.state, request)
            elif not joint_composition or 'objectiveRef' in request:
                objective = query_objective(turn.state, request)
            if objective:
                from .objectives import material_plan_for
                request['materialRole'] = objective['role']
            if comparison_read and not objective:
                request['purpose'] = 'QUERY'
            else:
                purpose_state = {'materials': material_plan_for([objective])} if objective else turn.state
                request['purpose'] = query_purpose(purpose_state, request)
        material_role = request.pop('materialRole', 'PRIMARY')
        if not host_prepared and not comparison_read and material_role == 'PRIMARY' and request.get('purpose') == 'QUERY':
            from .scope_candidates import check_released_form_subject
            check_released_form_subject(turn, origin, request)
        def remember_query(prepared):
            from .condition_context import prepare as prepare_conditions
            from .material_plan import request_key
            if objective and objective.get('capability') == 'VALUES' and objective.get('dataPeriod'):
                if (prepared.get('basis') or {}).get('kind') == 'FACTS':
                    from .budget_preparation import bind_objective_periods
                    selected_source = (model_request.get('basis') or {}).get('sourceRef') or objective.get('sourceRef')
                    if not selected_source:
                        raise AnalysisError('INVALID_OBJECTIVE_PERIOD', '请提供这次取值沿用的来源，以核对其数据时期。')
                    bind_objective_periods(turn.service, [{**objective, 'sourceRef': selected_source}])
                else:
                    from .budget_period_selection import bind_value_period
                    bind_value_period(prepared, objective['dataPeriod'])
            prepare_conditions(turn, prepared, origin)
            key = request_key(prepared)
            roles = original_turn.state.setdefault('materialQueryRoles', {})
            roles[key] = material_role
            if objective:
                original_turn.state.setdefault('materialQueryObjectives', {})[key] = objective['objectiveRef']
            while len(roles) > 128:
                expired = next(iter(roles))
                del roles[expired]
                original_turn.state.get('materialQueryObjectives', {}).pop(expired, None)
            return prepared
        adopted = [ref for ref in turn.state.get('historyReferences', [])
                   if ref['use'] in ('FACTS', 'MEMBERS') and ref['role'] == material_role]
        if objective and objective.get('membersFromObjective'):
            from .objectives import resolve_dependencies
            resolve_dependencies(turn)
            cohort = objective.get('resolvedMemberSource')
            if not cohort:
                raise AnalysisError('OBJECTIVE_MEMBERS_PENDING', '先执行选定的取值目标，取得实际筛选结果后再沿用这些成员。',
                                    {'objectiveRef': objective['membersFromObjective']})
            adopted = [{'use': 'MEMBERS', 'sourceRef': cohort}]
        if (not host_prepared and material_role == 'PRIMARY' and
                (request.get('groupBy') or 'groupBy' not in request and (turn.state.get('queryIntent') or {}).get('grouping'))):
            nearest = regroup_subject(turn)
            if nearest:
                from .source_views import register_selections
                eligible = {item['sourceRef'] for item in register_selections(turn, nearest)}
                ref = (request.get('basis') or {}).get('sourceRef')
                if ref and ref not in eligible or len(eligible) > 1 and not ref:
                    raise AnalysisError('FOLLOWUP_CONTEXT_MISMATCH', '按最近一次结果的机构分组，请选择该结果的成员来源。',
                                        {'candidates': [{'kind': 'MEMBERS', 'sourceRef': key} for key in sorted(eligible)]})
                if eligible:
                    ref = ref or next(iter(eligible))
                    request['basis'] = {'kind': 'MEMBERS', 'sourceRef': ref}
                    adopted = [{'use': 'MEMBERS', 'sourceRef': ref}]
        if not host_prepared and adopted and not request.get('basis'):
            if len(adopted) != 1:
                raise AnalysisError('HISTORY_SOURCE_SELECTION', '这项查询有多个已选来源，请在 basis 指定本次使用的来源。',
                    {'candidates': [{'kind': ref['use'], 'sourceRef': ref['sourceRef']} for ref in adopted]})
            request['basis'] = {'kind': adopted[0]['use'], 'sourceRef': adopted[0]['sourceRef']}
        elif not host_prepared and adopted and not any(
                request['basis'].get('kind') == ref['use'] and request['basis'].get('sourceRef') == ref['sourceRef']
                for ref in adopted):
            raise AnalysisError('HISTORY_SOURCE_CONFLICT', '查询用途或来源与本轮已选对象不一致。省略 basis 可沿用唯一选择，调整对象请更新任务声明。',
                                {'candidates': [{'kind': ref['use'], 'sourceRef': ref['sourceRef']} for ref in adopted]})
        check_query(turn, origin, request)
        from .condition_context import bind_allocation_scenario
        bind_allocation_scenario(turn.state, request)
        model_request = request
        from .scope_candidates import bind as bind_scope_candidates
        request = bind_scope_candidates(turn, origin, request)
        from .history_references import apply_source_paths
        if any(b.get('recoveryExecutionId') for b in request.get('scope', {}).get('bindings', [])):
            apply_source_paths(turn, origin, request, material_role)
            return remember_query(request)
        from .source_views import query_basis
        from .query_lineage import scope_terms
        model_basis = request.get('basis') or {}
        request = query_basis(turn, origin, request)
        path_terms = apply_source_paths(turn, origin, request, material_role)
        basis_scope_terms = scope_terms(turn, origin, model_request, model_basis.get('sourceRef'))
        if comparison_read and model_basis.get('kind') == 'INTENT':
            from .query_comparison import confirmed_coordinate_terms
            basis_scope_terms.extend(confirmed_coordinate_terms(turn, origin, model_request))
        if (request.get('basis') or {}).get('kind') == 'MEMBERS':
            # Only the projected member axes replace inherited coordinates.
            # changed_fields derives population when organization is one of those axes.
            context = turn.state.setdefault('followupContext', {'mode': 'CONTINUE'})
            context['changedDimensions'] = sorted(set(context.get('changedDimensions', [])) |
                                                  set(request['basis'].get('memberDimensions', [])))
            if model_basis.get('sourceRef'):
                source = turn.service.store.get_source_view(turn.service.owner, model_basis['sourceRef'])
                turn.state['selectedResultScope'] = {'selections': [deepcopy(source['selection'])]}
        from .scope_changes import reconcile_selectors, retained_selector_terms, reconcile_period, apply_query_scopes
        if (request.get('basis') or {}).get('kind') != 'FACTS':
            apply_query_scopes(turn.state, request)
            if comparison_read:
                from .query_comparison import bind_shared_member_choices, remove_repeated_member_conditions
                bind_shared_member_choices(turn.state, request)
                remove_repeated_member_conditions(request)
        reconcile_selectors(turn, request)
        reconcile_period(turn.state, request)
        from .dimension_scopes import inherit, check_scope_evidence, scenario_target_choices, scope_identity, selector_evidence
        history = turn.state.get('inheritedDimensionScopes', [])
        current_scenarios = scenario_target_choices(history, model_request.get('intentDraft') or {},
                                                     turn.state.get('request') or request.get('question', ''))
        scoped_scenario_terms = {term for record in history if scope_identity(record) in current_scenarios
                                 for term in selector_evidence(record['draft']['selector'])}
        result = _inherit_business_request(turn, origin, request, source_ref=model_basis.get('sourceRef'),
                                           scoped_scenario_terms=scoped_scenario_terms)
        if (result.get('basis') or {}).get('kind') != 'FACTS':
            from .dimension_scopes import current_organization
            for scope in (result.get('intentDraft') or {}).get('dimensionScopes', []):
                current_organization(scope, result.get('question', ''))
            result = inherit(turn, result, current_scenarios=current_scenarios)
            terms = retained_selector_terms(turn.state, result)
            terms.extend(basis_scope_terms)
            terms.extend(path_terms)
            if terms:
                result['contextText'] = ' '.join(dict.fromkeys([result.get('contextText', ''), *terms])).strip()
            if comparison_read or (model_basis.get('kind') == 'MEMBERS' and result.get('groupBy')):
                from .budget_period_selection import remove_repeated_period_condition
                remove_repeated_period_condition(result)
            from .allocation_evidence import previous_allocation_window
            historical = previous_allocation_window(turn.state)
            if historical:
                from .budget_period_selection import annual_caption_year
                years = {int(p[:4]) for p in historical['periods']}
                original_targets = (model_request.get('intentDraft') or {}).get('targets') or []
                quotes = {t['id']: t['periodText'] for t in original_targets
                          if annual_caption_year(t.get('periodText') or '') in years}
                if quotes:
                    result['contextText'] = ' '.join(filter(None, (result.get('contextText'), historical['quote'])))
                    for target in (result.get('intentDraft') or {}).get('targets', []):
                        if target['id'] in quotes:
                            target['periodText'] = quotes[target['id']]
                    if len(quotes) == len(original_targets):
                        scope = result.setdefault('scope', {})
                        for field in ('periodCode', 'periodRequest'):
                            scope.pop(field, None)
                            if field in (model_request.get('scope') or {}):
                                scope[field] = deepcopy(model_request['scope'][field])
            from .language_evidence import bind
            result = bind(turn, result)
            draft = result.get('intentDraft') or {}
            if draft.get('valueFilter') is not None:
                from .value_predicates import validate
                draft['valueFilter'] = validate(draft['valueFilter'], {t['id'] for t in draft.get('targets', [])})
        check_scope_evidence(result)
        if result.get('intentDraft') is not None:
            result['intentDraft'].setdefault('sharedConditions', [])
            result['intentDraft'].setdefault('targets', [])
        # A speculative query has a local scope. Only explicit declaration/adoption
        # changes the analysis base; asynchronous completions cannot overwrite it.
        result = remember_query(result)
        original_turn.state.setdefault('businessEvidence', {}).update(turn.state.get('businessEvidence', {}))
        return result
    result = _inherit_request(turn, origin, request)
    year = turn.state.get('queryIntent', {}).get('formExecutionYear')
    if year and origin.get('originalToolName') == 'execute_semantic_plan':
        return _apply_form_year(result, year)
    return result


def _inherit_business_request(turn, origin, request, source_ref=None, scoped_scenario_terms=()):
    result = deepcopy(request)
    confirmed_requests = []
    retained_scenarios = set()
    released = set()
    if turn is not None and turn.state.get('request'):
        # The user text is supplied by the host, never reconstructed from model-selected member codes.
        result['question'] = turn.state['request']
    if (result.get('basis') or {}).get('kind') == 'FACTS':
        result.pop('contextText', None)
        return result
    # Only inherit previously declared business text. Recall and candidate
    # combinations are rebuilt by the server; never copy a member result subset.
    result.pop('contextText', None)
    if turn.state.get('followupContext', {}).get('mode') == 'NEW':
        changes = _changes(turn)
        prior = turn.state.get('inheritedSystemRequest', {})
        scope = result.setdefault('scope', {})
        period_changed = ('period' in changes or any(t.get('periodText') and t['periodText'] in result.get('question', '')
                         for t in (result.get('intentDraft') or {}).get('targets', [])))
        if not period_changed:
            if prior.get('scope'):
                scope.pop('periodCode', None)
                scope.pop('periodRequest', None)
                scope.update(deepcopy(prior['scope']))
            if prior.get('periodTexts'):
                result['contextText'] = ' '.join(prior['periodTexts'])
    if turn.state.get('followupContext', {}).get('mode', 'CONTINUE') == 'CONTINUE':
        changes = _changes(turn)
        previous_intent = turn.state.get('previousQueryIntent', {})
        terms = [value for field, value in previous_intent.items()
                 if field in ('metric', 'population', 'scenario', 'period') and field not in changes
                 and isinstance(value, str) and value.strip() and value not in result.get('question', '')]
        # Changing root -> children changes population, but retains the declared root.
        # Only an explicit hierarchy relation may reuse that prior root, never an arbitrary contextText.
        prior_root = previous_intent.get('population')
        hierarchy_roots = []
        for relation in result.get('intentDraft', {}).get('relations', []):
            root = (relation.get('hierarchy') or {}).get('rootText')
            if (relation.get('type') == 'HIERARCHY' and root and root == prior_root
                    and root not in result.get('question', '')):
                hierarchy_roots.append(root)
        for scope in result.get('intentDraft', {}).get('dimensionScopes', []):
            root = (scope.get('selector') or {}).get('rootText')
            if root and root == prior_root and root not in result.get('question', ''):
                hierarchy_roots.append(root)
        released = set()
        source_texts = []
        confirmed_requests = []
        confirmed = _confirmed_business_terms(turn, origin, changes, released, source_texts, confirmed_requests,
                                              result.get('intentDraft', {}).get('dimensionScopes', []), retained_scenarios)
        terms = [term for term in terms if term not in released
                 and (not source_texts or any(term in source for source in source_texts))]
        # A summary such as "指标名+旧情景" is not a new business atom. If the
        # server already split it, retain those verified atoms after a value switch.
        terms = [term for term in terms if term in confirmed or not (
            any(part and part in term for part in released)
            and _covered_by_terms(term, set(confirmed) | released))]
        # A hierarchy changes the selected population, not its explicitly named root.
        # A different organization still releases the previous root normally.
        terms.extend(root for root in hierarchy_roots
                     if not source_texts or any(root in source for source in source_texts))
        terms.extend(confirmed)
        if 'period' not in changes:
            period = _inherit_confirmed_period(result, confirmed_requests)
            if period:
                terms.append(period)
        _inherit_phrase_quotes(result, confirmed_requests, terms)
        from .result_coverage import requested_scope_terms
        terms.extend(requested_scope_terms(turn.state, result, changes, released))
        active_evidence = result.get('question', '') + ' ' + ' '.join(terms)
        draft = result.get('intentDraft') or {}
        phrases = list(draft.get('sharedConditions', [])) + [phrase for target in draft.get('targets', [])
                                                           for phrase in target.get('businessPhrases', [])]
        for phrase in phrases:
            restored = [term for term in released if term and term not in active_evidence
                        and term in phrase.get('text', '')]
            if restored:
                raise AnalysisError('QUERY_DRAFT_EVIDENCE_INVALID', '检索表达恢复了本轮已解除的历史条件。',
                                    {'releasedConditions': sorted(restored), 'retrievalText': phrase.get('text')})
        if terms:
            result['contextText'] = ' '.join(dict.fromkeys(terms))
    grouping = turn.state.get('queryIntent', {}).get('grouping')
    period = (result.get('scope') or {}).get('periodRequest') or {}
    question = result.get('question') or ''
    if (not grouping and 'groupBy' not in result and turn.state.get('mode') == 'DIRECT'
            and not turn.state.get('comparisonPlan') and result.get('purpose', 'QUERY') == 'QUERY'
            and period.get('kind') == 'PERIOD' and (period.get('start') or {}).get('type') == 'QUARTER'
            and len((result.get('intentDraft') or {}).get('targets', [])) == 1
            and '季度' in question and re.search(r'多少|合计|总额|总量', question)
            and not re.search(r'月|明细|构成|分别|不(?:要|用|需)合计', question)):
        # The native service decides whether this measure can be aggregated.
        # Its quarter receipt retains the underlying months and their value states.
        grouping = '季度'
    if grouping and 'groupBy' not in result:
        # The host forwards the declared business grouping once; the application
        # resolves it. An explicit query grouping (including [] for detail) wins:
        # a reference/detail query need not share the main analysis grain.
        from .condition_context import annual_allocation_operand
        calendar_group = re.fullmatch(r'(?:按|分)?(?:月(?:份|度)?|季(?:度)?|半年|周|旬|日)(?:分组|汇总)?', grouping.strip())
        annual = annual_allocation_operand(turn.state, result) if calendar_group else None
        if annual:
            result.setdefault('scope', {}).setdefault('periodRequest', {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': annual}})
        else:
            result['groupBy'] = [grouping]
    selectors = ([turn.service.store.get_source_view(turn.service.owner, source_ref)['selection']]
                 if source_ref else _selectors(turn))
    anchors = _inherited_tables(turn, selectors)
    from .query_lineage import original_request, selected_result_sets
    previous = {}
    source_scenes = []
    for selection, capture, _, _ in anchors:
        if _same_source(capture, origin) and capture.get('originalToolName') == 'execute_budget_query':
            receipt = (turn.service.sources.for_capture(capture).raw_receipt(capture['response'])
                       if capture.get('response') else {})
            selected_set = (result.get('basis') or {}).get('source', {}).get('resultSetId') if source_ref else None
            prior = original_request(capture, receipt, selection, selected_set)
            previous[digest(prior)] = prior
            for item in selected_result_sets(receipt, selection, selected_set):
                source_scenes.append({member['term'] for member in item.get('resolvedTerms', [])
                                      if member.get('dimensionCode') == 'MD_SCENE' and member.get('term')})
    # A phrase-only native scene has no dimensionScope record. Its history still
    # belongs to the operand that selected it, even when another read uses the same form.
    from .dimension_scopes import declared_scenario_targets
    old_scenes = retained_scenarios.union(*source_scenes)
    draft = result.get('intentDraft') or {}
    owned = declared_scenario_targets(draft, result.get('question', ''), old_scenes)
    if owned and old_scenes:
        remaining = [target for target in draft.get('targets', []) if target['id'] not in owned]
        evidence = result.get('question', '') + ' ' + result.get('contextText', '')
        if (remaining and not scoped_scenario_terms and len(old_scenes) == 1
                and all(source_scenes) and 'scenario' not in _changes(turn)):
            scene, = old_scenes
            if scene not in released and scene in evidence:
                for target in remaining:
                    target.setdefault('businessPhrases', []).append({'text': scene, 'sourceText': scene})
        released.update(old_scenes)
        retained_scenarios.clear()
    # Mixed target scenarios inherit through scoped native conditions. Restoring the same
    # old phrase into sharedConditions would also impose it on the explicitly changed side.
    if scoped_scenario_terms:
        released = released | set(scoped_scenario_terms) | retained_scenarios
        retained_scenarios.clear()
    if len(previous) > 1:
        from .query_lineage import restore_shared_conditions
        restore_shared_conditions(result, list(previous.values()), released,
                                  retained_scenarios if len(retained_scenarios) == 1 else ())
    if len(previous) == 1:
        prior = next(iter(previous.values()))
        changed = _changes(turn)
        from .query_lineage import restore_targets
        restore_targets(result, prior, changed, released)
        if any(item['use'] == 'REQUERY' for item in turn.state.get('historyReferences', [])):
            prior_scope = prior.get('scope') or {}
            replay_scope = result.setdefault('scope', {})
            for role, names in (('task', ('taskCodes', 'taskNames')), ('form', ('formCodes', 'formNames'))):
                if role not in changed and not any(replay_scope.get(name) for name in names):
                    replay_scope.update({name: deepcopy(prior_scope[name]) for name in names if prior_scope.get(name)})
            from .scope_candidates import inherit
            inherit(replay_scope, prior_scope, changed)
            original_filter = (prior.get('intentDraft') or {}).get('valueFilter')
            if original_filter and 'metric' not in changed and not (result.get('basis') or {}).get('kind'):
                result.setdefault('intentDraft', {}).setdefault('valueFilter', deepcopy(original_filter))
        # A confirmed scenario may originally have been written inside every
        # target instead of sharedConditions. Its native dimension establishes
        # the same condition either way. Retain only a unique unchanged scenario;
        # partial updates and [] preserve other dimensions; explicit clears do not.
        if len(retained_scenarios) == 1:
            draft = result.setdefault('intentDraft', {})
            scenario = next(iter(retained_scenarios))
            phrases = draft.get('sharedConditions', []) + [phrase for target in draft.get('targets', [])
                                                           for phrase in target.get('businessPhrases', [])]
            if not any(scenario == phrase.get('text') or any(scenario in parts for parts in phrase.get('alternatives', []))
                       for phrase in phrases):
                draft.setdefault('sharedConditions', []).append({'text': scenario, 'sourceText': scenario})
        scope = result.setdefault('scope', {})
        for field, intent in (('periodCode', 'period'), ('periodRequest', 'period')):
            if intent == 'period' and any(t.get('periodText') for t in result.get('intentDraft', {}).get('targets', [])):
                continue
            if intent in changed or field not in prior.get('scope', {}):
                continue
            value = prior['scope'][field]
            if field in scope and _business_scope_key(scope[field]) != _business_scope_key(value):
                raise AnalysisError('FOLLOWUP_SCOPE_CONFLICT', '关联追问改变了未声明变化的查询范围。')
            scope.setdefault(field, deepcopy(value))
    # Only this turn's explicit source names constrain discovery. Adopted
    # historical task/form pairs travel independently as verified preferences.
    for name, field, model in (('task', 'taskNames', 'BUDGET_TASK'), ('form', 'formNames', 'BUDGET_FORM_TEMPLATE')):
        term = turn.state.get('queryIntent', {}).get(name)
        scope = result.get('scope') or {}
        if (term and term in result.get('question', '') and not scope.get(field)
                and not scope.get(field.replace('Names', 'Codes'))
                and not any(b.get('modelCode') == model for b in scope.get('bindings', []))):
            result.setdefault('scope', {})[field] = [term]
    year = turn.state.get('queryIntent', {}).get('formExecutionYear')
    if year and not any(t.get('periodText') for t in result.get('intentDraft', {}).get('targets', [])):
        scope = result.setdefault('scope', {})
        expected = f'{year}N0001'
        if scope.get('periodCode', expected) != expected:
            raise AnalysisError('FORM_EXECUTION_PERIOD_CONFLICT', '数据加载时期与本轮明确限定的年度不一致。')
        if not scope.get('periodRequest'):
            scope.setdefault('periodCode', expected)
    if any(item['use'] == 'REQUERY' for item in turn.state.get('historyReferences', [])) and turn.state.get('followupContext', {}).get('mode', 'CONTINUE') == 'CONTINUE':
        # Scope and its provenance travel together. Only retain explicit, confirmed
        # fields actually present in this request; never reintroduce an old form
        # after a user changes the metric/form or selects a different binding.
        changed = _changes(turn)
        evidence = [name for prior in confirmed_requests
                    for field, role in (('taskNames', 'task'), ('taskCodes', 'task'),
                                        ('formNames', 'form'), ('formCodes', 'form')) if role not in changed
                    for name in prior.get('scope', {}).get(field, [])
                    if name in result.get('scope', {}).get(field, [])]
        evidence.extend(binding['text'] for prior in confirmed_requests
                        for binding in prior.get('scope', {}).get('bindings', [])
                        if binding in result.get('scope', {}).get('bindings', []))
        if evidence:
            result['contextText'] = ' '.join(dict.fromkeys([result.get('contextText', ''), *evidence])).strip()
    return result


def _inherit_phrase_quotes(result, requests, terms):
    """Keep literal source spans composed entirely of retained, confirmed terms.

    Joining 净利润 and 预算 with a space must not invalidate the earlier quote
    净利润预算. A quote containing a replaced value cannot be reconstructed this way.
    """
    sources = [request.get('question', '') + ' ' + request.get('contextText', '') for request in requests]
    parts = {re.sub(r'\s+', '', term) for term in terms if isinstance(term, str) and term.strip()}

    def retained(value):
        text = re.sub(r'\s+', '', value)
        reachable = {0}
        for at in range(len(text)):
            if at in reachable:
                reachable.update(at + len(part) for part in parts if text.startswith(part, at))
        return bool(text) and len(text) in reachable

    draft = result.get('intentDraft') or {}
    phrases = list(draft.get('sharedConditions', [])) + [phrase for target in draft.get('targets', [])
                                                        for phrase in target.get('businessPhrases', [])]
    for phrase in phrases:
        # The public tool no longer asks models to repeat sourceText. The phrase
        # itself may still be a verified historical span (e.g. 净利润预算), whose
        # retained native atoms were separated in contextText. Reuse that exact
        # span only when it occurs in the source and all its atoms survived.
        quote = phrase.get('sourceText') or phrase.get('text', '')
        if not quote or not any(quote in source for source in sources):
            continue
        if retained(quote):
            terms.append(quote)
        elif phrase.get('text') and phrase['text'] in quote and retained(phrase['text']):
            # A verified historical sentence may include discourse or values that
            # were replaced this turn. Retain only this still-confirmed literal
            # span, rather than requiring the model to rewrite the same evidence.
            phrase['sourceText'] = phrase['text']
            terms.append(phrase['text'])


def _inherit_confirmed_period(result, requests):
    """Reuse explicit request periods, never the first runtime cell's shifted period."""
    explicit = {digest({key: request.get('scope', {})[key] for key in ('periodCode', 'periodRequest')
                        if key in request.get('scope', {})}):
                {key: request.get('scope', {})[key] for key in ('periodCode', 'periodRequest')
                 if key in request.get('scope', {})} for request in requests}
    explicit = {key: value for key, value in explicit.items() if value}
    if len(explicit) == 1:
        scope = result.setdefault('scope', {})
        scope.pop('periodCode', None)
        scope.pop('periodRequest', None)
        scope.update(deepcopy(next(iter(explicit.values()))))
    periods = {target.get('periodText') for request in requests
               for target in (request.get('intentDraft') or {}).get('targets', [])}
    periods.discard(None)
    if not periods and len(explicit) == 1:
        # The previous successful request can bind its calendar year entirely in
        # the structured scope. It supplies the same evidence as a target caption.
        confirmed = next(iter(explicit.values()))
        native = confirmed.get('periodRequest') or {}
        year = (native.get('start') or {}).get('year')
        if type(year) is int and native == {'kind':'PERIOD','start':{'type':'YEAR','year':year}}:
            periods.add(f'{year}年')
    if len(periods) != 1:
        return None
    period = next(iter(periods))
    # These requests passed native language resolution. Its confirmed caption
    # can normalize the user's wording (26年 -> 2026年). Requiring another
    # literal match here discards that proof and makes the next query fail.
    # Reuse the explicit target period, never a runtime cell's shifted period.
    for target in result.get('intentDraft', {}).get('targets', []):
        target['periodText'] = period
    # An explicitly annual request must not drift to January through a model's
    # synthetic periodRequest. Nonannual periods remain with the budget resolver.
    from .budget_period_selection import annual_caption_year
    year = annual_caption_year(period)
    if year and not explicit:
        scope = result.setdefault('scope', {})
        scope.pop('periodRequest', None)
        scope['periodCode'] = f'{year}N0001'
    return period


def _confirmed_business_terms(turn, origin, changes, released=None, source_texts=None, confirmed_requests=None, proposed_scopes=(), retained_scenarios=None):
    """Recover explicit phrases from selected successful captures, not from opening defaults or a model summary."""
    from .dimension_scopes import concept, changed_dimensions
    scope = turn.state.get('selectedResultScope', turn.state.get('inheritedScope', {}))
    refs = list(dict.fromkeys(scope.get('captureRefs', [])
                + [item['captureRef'] for item in scope.get('selections', [])]))
    if not refs:
        # A runtime outage may leave no fact selection. Its completed language
        # resolution is still usable; never recover amounts or scope completeness from it.
        from .conversation_context import selected_contexts
        refs = list(dict.fromkeys(ref for context in selected_contexts(turn.state)
                                  for ref in context.get('captureRefs', []) or []))
    dimension_changes = changed_dimensions(turn.state)
    standard_fields = {'MD_ORG': 'population', 'MD_SCENE': 'scenario', 'DATATIME': 'period'}
    standard_aliases = {'MD_ORG': ['组织机构'], 'MD_SCENE': ['情景'], 'DATATIME': ['时期']}
    from .conversation_context import inheritance_intents
    prior_intents = inheritance_intents(turn.state)
    previous_metrics = [intent['metric'] for intent in prior_intents if intent.get('metric')]
    terms = []
    for ref in refs:
        try:
            capture = turn.service.store.get_capture(turn.service.owner, ref)
        except AnalysisError as error:
            if error.code != 'NOT_FOUND':
                raise
            continue
        if capture.get('originalToolName') != 'execute_budget_query' or not _same_source(capture, origin):
            continue
        receipt = turn.service.sources.for_capture(capture).raw_receipt(capture['response'])
        data = receipt.get('data') or {}
        results = data.get('resultSets', [])
        resolution = data.get('resolution') or {}
        resolved_targets = data.get('targets', [])
        language_only = not results and resolution.get('exactRecallComplete') and resolved_targets
        if receipt.get('status') not in ('SUCCEEDED', 'PARTIAL') and not (
                receipt.get('status') == 'FAILED' and language_only):
            continue
        if not results and not language_only:
            continue
        resolved_members = [member for result in results for member in result.get('resolvedTerms', [])]
        if not results:
            resolved_members = [{'term': condition.get('term'), 'dimensionCode': entry.get('dimCode')}
                for target in resolved_targets for condition in target.get('allOf', [])
                for member in condition.get('anyOf', []) for entry in data.get('dimensionCatalog', [])
                if member.get('baseDataCode') == entry.get('valueDomain')]
        from .query_lineage import original_request
        request = original_request(capture, receipt)
        if confirmed_requests is not None:
            confirmed_requests.append(request)
        draft = request.get('intentDraft') or {}
        # Scope-bound names may have been removed from target terms by the native
        # resolver (e.g. a hierarchy root also present in sharedConditions).
        # Their confirmed dimension still determines whether they can be inherited.
        from .query_lineage import scope_phrase_terms
        query_dimensions = set(dimension_changes)
        for scope in draft.get('dimensionScopes', []):
            codes = {item.get('dimCode') for item in data.get('scopeResolution', [])
                     if item.get('status') == 'RESOLVED' and item.get('id') == scope.get('id')} - {None}
            if len(codes) == 1:
                # Explicitly adopted FACTS can outlive the session's scope index.
                # Compare a supplied selector against the native source proof too;
                # never require a second declaration merely to release an old root.
                aliases = {concept(scope.get('dimensionHint')), *(concept(code) for code in codes)}
                aliases.update(concept(alias) for entry in data.get('dimensionCatalog', [])
                               if entry.get('dimCode') in codes
                               for alias in [entry.get('label'), *entry.get('names', [])] if alias)
                proposed = [item for item in proposed_scopes if concept(item.get('dimensionHint')) in aliases]
                if len(proposed) == 1:
                    # Native scope proof also authorizes an explicitly reused
                    # root/member when the session's scope index is absent.
                    # Intersect actual proposed names; ALL/MEMBERS cannot revive
                    # an old root merely because it existed in the source.
                    old_names = set(scope_phrase_terms(scope.get('selector', {})))
                    terms.extend(text for text in scope_phrase_terms(proposed[0].get('selector', {}))
                                 if text in old_names)
                if len(proposed) == 1 and proposed[0].get('selector') != scope.get('selector'):
                    query_dimensions.update(concept(code) for code in codes)
                    if released is not None:
                        previous_intent = turn.state.get('previousQueryIntent', {})
                        released.update(previous_intent[field] for code in codes
                                        if (field := standard_fields.get(code)) in previous_intent)
                        population = previous_intent.get('population')
                        if isinstance(population, str) and any(text in population for text in scope_phrase_terms(scope.get('selector', {}))):
                            released.add(population)
                resolved_members.extend({'term': text, 'dimensionCode': next(iter(codes))}
                                        for text in scope_phrase_terms(scope.get('selector', {})))
        targets = draft.get('targets', [])
        # Supplement only unambiguous shared wording. Different target scenarios in
        # a comparison must not be flattened into one inherited condition.
        common = set.intersection(*({phrase.get('text') for phrase in target.get('businessPhrases', [])}
                                    for target in targets)) if targets else set()
        phrases = draft.get('sharedConditions', []) + [phrase for target in targets
            for phrase in target.get('businessPhrases', []) if phrase.get('text') in common]
        # A submitted phrase can span several confirmed dimensions (e.g. 净利润预算).
        # Inherit the declared, actually matched segmentation so changing its scenario
        # cannot reintroduce that scenario through the original combined phrase.
        resolved = {member.get('term') for member in resolved_members}
        matched_ids = {result.get('targetId') for result in results}
        resolved.update(term for target in data.get('targets', []) if target.get('id') in matched_ids
                        for term in target.get('titleTerms', []))
        inherited_phrases = []
        for phrase in phrases:
            parts = list(dict.fromkeys(part for alternative in phrase.get('alternatives', [])
                                      if all(part in resolved for part in alternative) for part in alternative))
            if phrase.get('text') not in resolved and parts and all(part in phrase.get('sourceText', '') for part in parts):
                if released is not None: released.update((phrase['text'], phrase['sourceText']))
                inherited_phrases.extend({'text': part, 'sourceText': part} for part in parts)
            else:
                inherited_phrases.append(phrase)
        source = request.get('question', '') + ' ' + request.get('contextText', '')
        if source_texts is not None: source_texts.append(source)
        for phrase in inherited_phrases:
            text, quote = phrase.get('text', ''), phrase.get('sourceText', '')
            if not text or not quote or quote not in source:
                continue
            # The earlier model may have placed a scenario or another dimension in
            # the wrong intent field. A declared change still releases that exact
            # prior phrase; confirmed metadata must not silently reintroduce it.
            if any(intent.get(field) in (text, quote) for intent in prior_intents for field in changes):
                if released is not None: released.update((text, quote))
                continue
            codes = {member.get('dimensionCode') for member in resolved_members
                     if member.get('term') == text} - {None}
            aliases = set(codes)
            for code in codes:
                aliases.update(standard_aliases.get(code, []))
            for entry in data.get('dimensionCatalog', []):
                if entry.get('dimCode') in codes:
                    aliases.update([entry.get('label'), *entry.get('names', [])])
            if query_dimensions & {concept(alias) for alias in aliases if alias}:
                if released is not None: released.update((text, quote))
                continue
            fields = {standard_fields[code] for code in codes if code in standard_fields}
            if fields & changes:
                if released is not None: released.update((text, quote))
                continue
            if 'metric' in changes and not fields and (not codes or any(
                    text in metric or metric in text for metric in previous_metrics)):
                continue
            # Retain the smallest exact quote for this phrase. A scenario quote must not reintroduce a changed metric.
            terms.append(text if text in quote else quote)
            if fields == {'scenario'} and retained_scenarios is not None:
                retained_scenarios.add(text)
    return terms


def _covered_by_terms(text, terms):
    reached = {0}
    for at in range(len(text)):
        if at in reached:
            reached.update(at + len(part) for part in terms if part and text.startswith(part, at))
    return len(text) in reached


def _business_scope_key(value):
    if isinstance(value, list):
        return sorted(digest(item) for item in value)
    return value


def _business_targets_key(targets):
    # Identifiers, display labels and condition order do not change the business scope.
    return sorted(digest({'conditions': sorted(digest(sorted(
        (member['baseDataCode'], member['objectCode']) for member in condition.get('anyOf', [])))
        for condition in target.get('allOf', [])), 'titleTerms': sorted(set(target.get('titleTerms', [])))})
        for target in targets)


def _inherit_request(turn, origin, request):
    """在同来源、同绑定下补齐遗漏条件；不增加工具或模型往返。"""
    selectors = _selectors(turn)
    if not selectors or origin.get('originalToolName') not in ('execute_semantic_plan', 'discover_query_targets'):
        return request
    anchors = _inherited_tables(turn, selectors)
    _check_anchor_identifiers(turn, origin, request, anchors)
    if origin.get('originalToolName') != 'execute_semantic_plan':
        return request
    result = deepcopy(request)
    for step in result.get('plan', {}).get('steps', []):
        if step.get('operation') != 'BATCH_DATA_QUERY':
            continue
        own = {'request': result}
        bindings = _bindings(own, step['id'])
        matches = [(selection, capture, table) for selection, capture, table, _ in anchors
                   if _same_source(capture, origin) and bindings
                   and bindings == _bindings(capture, selection['stepId'])]
        queries = {_query_key(_query(capture, selection['stepId'])):
                   _query(capture, selection['stepId']) for selection, capture, _ in matches}
        # 多个不同主体不擅自选一个。已有审查会依据用户要求和实际输入检查。
        if len(queries) != 1:
            continue
        period_dimensions = {period['dimCode'] for _, _, table in matches for period in table['data'].get('resolvedPeriods', [])}
        step['batchQuery'] = _inherit_query(next(iter(queries.values())), step.get('batchQuery', {}), _changes(turn), period_dimensions)
    if result != request:
        applications = turn.state.setdefault('scopeApplications', [])
        record = {'submittedDigest': digest(request), 'effectiveDigest': digest(result), **_scope_identity(turn)}
        if record not in applications:
            applications.append(record)
    return result


@receipt_read_scope()
def query_anchors(turn):
    """返回已成功查询的完整身份；分组追问不靠模型重写长标识。"""
    if 'task' in _changes(turn):
        return []
    from .adapters.budget_v2 import task_form_endpoints
    result = []
    for selection, capture, _, _ in _inherited_tables(turn, _selectors(turn)):
        request = capture.get('request', {})
        for binding in sorted(_bindings(capture, selection['stepId'])):
            anchor = {'captureRef': selection['captureRef'], 'resourceId': capture['resourceId'], 'bindingRef': binding,
                      'contextId': request.get('contextId'), 'querySessionId': request.get('querySessionId')}
            endpoints = task_form_endpoints(binding)
            if endpoints:
                anchor['taskRef'], anchor['formRef'] = endpoints
            grouping = turn.state.get('queryIntent', {}).get('grouping')
            if grouping and capture.get('originalToolName') == 'execute_budget_query':
                anchor['groupBy'] = [grouping]
                anchor['queryTool'] = 'execute_budget_query'
            elif grouping and 'task' not in _changes(turn):
                anchor['discoverGroupingArguments'] = {
                    'contractVersion': '2.0', 'contextId': request.get('contextId'),
                    'querySessionId': request.get('querySessionId'), 'bindingRef': binding,
                    'groupingKeyword': grouping, 'requestId': 'grouping-' + digest([binding, grouping])[:24]}
            if anchor not in result:
                result.append(anchor)
    return result


def _check_anchor_identifiers(turn, origin, request, anchors):
    """只提示与已知绑定资源路径完全一致的身份笔误，不猜其他资源或静默改查询。"""
    if 'task' in _changes(turn):
        return
    known = set()
    for selection, capture, _, _ in anchors:
        if (_same_source(capture, origin)
                and capture.get('request', {}).get('contextId') == request.get('contextId')
                and capture.get('request', {}).get('querySessionId') == request.get('querySessionId')):
            known.update(_bindings(capture, selection['stepId']))
    from .adapters.budget_v2 import task_form_endpoints
    for reference in tuple(known):
        known.update(task_form_endpoints(reference) or ())
    if not known:
        return
    corrected, replacements = deepcopy(request), []

    def visit(value, path=''):
        if isinstance(value, dict):
            for key, child in value.items():
                child_path = path + '/' + key
                if key in ('bindingRef', 'resourceRef') and isinstance(child, str):
                    value[key] = match(child, child_path)
                elif key == 'resourceRefs' and isinstance(child, list):
                    value[key] = [match(item, child_path + '/' + str(index)) if isinstance(item, str) else item
                                  for index, item in enumerate(child)]
                else:
                    visit(child, child_path)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, path + '/' + str(index))

    def match(provided, path):
        if provided in known or '/resource/' not in provided:
            return provided
        resource_path = provided.split('/resource/', 1)[1]
        candidates = [ref for ref in known if '/resource/' in ref and ref.split('/resource/', 1)[1] == resource_path]
        if len(candidates) == 1:
            replacements.append({'path': path, 'provided': provided, 'expected': candidates[0]})
            return candidates[0]
        return provided

    visit(corrected)
    if replacements:
        raise AnalysisError('QUERY_REFERENCE_MISMATCH', '资源标识与当前已成功查询的绑定不一致；先修复标识，不修改分组、指标或范围试错。',
                            {'replacements': replacements, 'retryArguments': corrected, 'requiresSourceQuery': False,
                             'hint': 'retryArguments 只替换已知绑定身份，其他条件保留原样；按原工具重新提交该完整参数。不能据此认定来源不支持分组。'})


def _query_key(query):
    return digest({key: query.get(key) for key in ('metrics', 'batchDimensions', 'periodRequest', 'resultWhere', 'aggregation', 'having')})


def _row_keys(table, row_indices, changes):
    data = table['data']
    period_dims = {'DATATIME', *(item['dimCode'] for item in data.get('resolvedPeriods', []))}
    # 时期维度采用来源声明；没有展开成列的定位时期由下方独立检查。
    names = []
    for column in data['columns']:
        name = column['name']
        role = table['columnRoles'][name]
        if role['kind'] not in ('DIMENSION', 'PROPERTY'):
            continue
        dimension = role.get('dimCode', name)
        if ('period' in changes and dimension in period_dims or 'population' in changes and dimension not in period_dims
                or 'scenario' in changes and role['kind'] == 'DIMENSION' and dimension == 'MD_SCENE'):
            continue
        names.append(name)
    indices = [index for index, column in enumerate(data['columns']) if column['name'] in names]
    keys = {digest([row[index] for index in indices]) for row_index, row in enumerate(data['rows'])
            if row_indices is None or row_index in row_indices}
    return names, keys


def _preserves_query(previous, current, changes, period_dimensions=()):
    if 'population' not in changes:
        current_dims = {condition['dimCode']: condition for condition in current.get('batchDimensions', [])}
        for old in previous.get('batchDimensions', []):
            if ('period' in changes and (old['dimCode'] == 'DATATIME' or old['dimCode'] in period_dimensions)
                    or 'scenario' in changes and old['dimCode'] == 'MD_SCENE'):
                continue
            own = current_dims.get(old['dimCode'], {})
            if old.get('all'):
                continue
            for key, value in old.items():
                if key == 'where':
                    if not _includes(own.get(key), value):
                        return False
                elif key == 'hierarchy':
                    if any(own.get(key, {}).get(field) != val for field, val in value.items()):
                        return False
                elif own.get(key) != value:
                    return False
        for key in ('resultWhere', 'having'):
            if previous.get(key) and not _includes(current.get(key), previous[key]):
                return False
    if 'period' not in changes and previous.get('periodRequest') != current.get('periodRequest'):
        return False
    return True


def _grouped_selected_members(original, selection, table, rows, grouped, query, *, entire_selection=False):
    """A group's result rows lose their input keys. Check the executed MEMBERS basis against the saved selection."""
    from .adapters.budget_v2 import receipt_from_capture
    from .query_lineage import batch_origin_ids
    from .source_views import member_dimensions
    receipt = receipt_from_capture(original)
    proof = receipt_from_capture(grouped)['data'].get('sourceBasis') or {}
    basis = proof.get('basis') or {}
    source = basis.get('source') or {}
    if (basis.get('kind') != 'MEMBERS' or not receipt.get('executionId')
            or source.get('executionId') != receipt['executionId']
            or basis.get('querySessionId') != receipt.get('querySessionId')
            or basis.get('contextId') != receipt.get('context', {}).get('contextId')):
        return False
    columns = selection.get('columnNames') or [name for name, role in table['columnRoles'].items() if role['kind'] == 'METRIC']
    try:
        dimensions = member_dimensions(table, columns, receipt, selection.get('grain'))
    except AnalysisError:
        return False
    if set(dimensions) != set(basis.get('memberDimensions') or []):
        return False
    origins = batch_origin_ids(receipt, {**selection, 'columnNames': columns, 'rowIndices': rows})
    requested = set(source.get('factIds') or [])
    selected = {row['factId']: row.get('dimensions', {}) for rs in receipt['data'].get('resultSets', [])
                if rs.get('resultSetId') == source.get('resultSetId') for row in rs['rows']
                if row.get('factId') in requested and origins.intersection(row.get('originRefs', []))}
    if not requested or set(selected) != requested or any(not set(dimensions) <= coords.keys() for coords in selected.values()):
        return False
    expected = {tuple(coords[d] for d in dimensions) for coords in selected.values()}
    if entire_selection:
        from .query_lineage import selected_business_rows
        # MEMBERS projects fact rows onto member coordinates. Several value
        # columns can identify the same member in the selected result.
        cohort = set()
        for _, selected_rows in selected_business_rows(receipt, selection):
            for row in selected_rows:
                coords = row.get('dimensions', {})
                if not all(d in coords for d in dimensions):
                    return False
                cohort.add(tuple(coords[d] for d in dimensions))
        if expected != cohort:
            return False
    if expected != {tuple(coords.get(d) for d in dimensions) for coords in proof.get('memberTuples', [])}:
        return False
    # The ontology may split a composite cohort across native batches. Each
    # batch must be a subset of the original tuples, including cross-dimension pairings.
    constraints = {item['dimCode']: item for item in query.get('batchDimensions', [])}
    axes = [constraints.get(d, {}).get('values') for d in dimensions]
    if any(not isinstance(axis, list) or not axis for axis in axes):
        return False
    return prod(map(len, axes)) <= len(expected) and all(point in expected for point in product(*axes))


def _formula_dependencies(facts, accepted):
    """范围内目标可引用同一真实观察的依赖；不能凭同名坐标跨表借值。"""
    from .formulas import Expression, reference_candidates
    from .identity import same_form_observation
    known = {fact['factId']: fact for fact in facts}
    pending = [known[ref] for ref in accepted if ref in known]
    visited, dependencies = set(), set()
    while pending:
        fact = pending.pop()
        if fact['factId'] in visited:
            continue
        visited.add(fact['factId'])
        structure = fact.get('formulaStructure') or {}
        if (not fact.get('observationId') or not fact.get('bindingRef')
                or not fact.get('sourceContextId') or structure.get('status') != 'PARSED'):
            continue
        try:
            references = Expression(structure.get('expression')).references
        except AnalysisError:
            # 未解析或外部公式不扩大范围；原有公式检查保留具体断点。
            continue
        positions = {}
        by_key = {}
        for candidate in facts:
            if same_form_observation(fact, candidate):
                if candidate.get('cellKey'):
                    by_key[candidate['cellKey']] = candidate
                if candidate.get('cellAddress'):
                    positions.setdefault(candidate['cellAddress'], []).append(candidate)
        for address in set(references):
            candidates = reference_candidates(structure, address, positions, by_key)
            if len(candidates) == 1:
                dependency = candidates[0]
                dependencies.add(dependency['factId'])
                pending.append(dependency)
    return dependencies


@receipt_read_scope()
def validate_primary(turn, data):
    """只阻断主体实质扩围。参考事实、结构和文字表达不参与成员范围判断。"""
    from .source_views import validate_current_amounts
    validate_current_amounts(turn.state, data)
    regroup = regroup_subject(turn)
    validate_regroup_references(turn, (data.get('plan') or {}).get('selections', ()), regroup)
    selectors = regroup or _selectors(turn)
    if not selectors:
        return
    changes = _changes(turn)
    if regroup:
        changes = changes - {'population'}
    anchors = _inherited_tables(turn, selectors)
    if not anchors:
        return
    prepared = [(selection, capture, table, rows, *_row_keys(table, rows, changes))
                for selection, capture, table, rows in anchors]
    # A returned form cell can be a separate primary alongside a batch selection.
    # Only admit its exact source coordinate and the verified formula closure below.
    selected_cells = {(item['captureRef'], item['stepId'], item['observationId'], key)
                      for item in selectors if item.get('stepId') and item.get('observationId') and not item.get('batchId')
                      for key in item.get('cellKeys', [])}
    own_captures_by_ref = {}
    grouped_scopes = {}
    invalid, accepted_refs = [], set()
    for fact in data.get('facts', []):
        if fact.get('inputRole', 'PRIMARY') != 'PRIMARY' or not fact.get('captureRefs'):
            continue
        if selected_cells and any((ref, fact.get('stepId'), fact.get('observationId'), fact.get('cellKey')) in selected_cells
                                  for ref in fact['captureRefs']):
            accepted_refs.add(fact['factId'])
            continue
        accepted = False
        for selection, capture, table, rows, dimensions, allowed in prepared:
            for ref in fact['captureRefs']:
                if ref not in own_captures_by_ref:
                    own_captures_by_ref[ref] = turn.service.store.get_capture(turn.service.owner, ref)
            own_captures = [own_captures_by_ref[ref] for ref in fact['captureRefs']]
            if not any(_same_source(capture, own) for own in own_captures):
                continue
            target = fact.get('formContext', {}).get('target', {})
            original_targets = [metric.get('context', {}).get('target', {}) for metric in table.get('metrics', [])]
            if target and not any(
                    ('task' in changes or target.get('mainTaskId') == old.get('mainTaskId')) and
                    ('population' in changes or target.get('organizationCategory') == old.get('organizationCategory'))
                    for old in original_targets):
                continue
            if 'period' not in changes:
                period_values = {value for period in table['data'].get('resolvedPeriods', []) for value in period.get('values', [])}
                if not period_values:
                    period_values = {metric.get('context', {}).get('period') for metric in table.get('metrics', [])} - {None}
                if fact.get('period') is not None and period_values and fact['period'] not in period_values:
                    continue
            actual = fact.get('dimensions', {})
            if regroup and not any(own.get('captureRef') == selection['captureRef'] or
                                  own.get('captureRef') in turn.state.get('queryCaptureRefs', ()) for own in own_captures):
                continue
            if (not regroup or selection['captureRef'] in fact['captureRefs']) and all(dimension in actual for dimension in dimensions):
                accepted = digest([actual[dimension] for dimension in dimensions]) in allowed
            if not accepted and fact.get('batchId'):
                for own in own_captures:
                    if not _same_source(capture, own):
                        continue
                    current = _query(own, fact['stepId'])
                    if (own.get('request', {}).get('basis') or {}).get('kind') == 'MEMBERS':
                        if (current.get('aggregation') or {}).get('groupBy'):
                            key = (id(selection), own['captureRef'], fact['stepId'])
                            if key not in grouped_scopes:
                                grouped_scopes[key] = _grouped_selected_members(capture, selection, table, rows, own, current,
                                                                             entire_selection=bool(regroup))
                            accepted = grouped_scopes[key]
                    elif rows is None and not regroup:
                        previous = _query(capture, selection['stepId'])
                        period_dimensions = {period['dimCode'] for period in table['data'].get('resolvedPeriods', [])}
                        accepted = _preserves_query(previous, current, changes, period_dimensions)
                    if accepted:
                        break
            if accepted:
                break
        if accepted:
            accepted_refs.add(fact['factId'])
        else:
            invalid.append({'factRef': fact['factId'], 'objectId': fact.get('sourceObjectId', fact.get('objectId')),
                            'dimensions': fact.get('dimensions', {})})
    if invalid:
        dependencies = _formula_dependencies(data.get('facts', []), accepted_refs)
        invalid = [item for item in invalid if item['factRef'] not in dependencies]
    if invalid:
        raise AnalysisError('FOLLOWUP_SCOPE_MISMATCH', '本轮 PRIMARY 超出了已选来源的对象或时期范围。请核对主体与对照来源，追问沿用已确认条件。',
                            {**_scope_identity(turn), 'invalidFactCount': len(invalid),
                             'examples': invalid[:5], 'requiresSourceQuery': False, 'requiresBuild': True,
                             'path': '/selections'})


def _confirmed_primary_rows(turn, artifact, inputs):
    """Reconnect a continued cohort only when the previous members and the report objectives agree."""
    from .source_views import match_members, register_selections
    if turn.state.get('followupContext', {}).get('mode', 'CONTINUE') != 'CONTINUE':
        return None
    primary = [item for item in inputs if item.get('role') == 'PRIMARY']
    if len(primary) != 1:
        return None
    item = primary[0]
    ref = item.get('sourceRef')
    if not ref or not item['selection'].get('batchId') or not any(
            peer.get('role') == 'REFERENCE' and peer.get('sourceRef') == ref for peer in inputs):
        return None
    objectives = [o for o in (artifact.get('computationIntent') or {}).get('objectives', [])
                  if o.get('role', 'PRIMARY') == 'PRIMARY']
    if not objectives or any(o.get('sourceRef') != ref or not o.get('factRefs') for o in objectives):
        return None
    aliases = {}
    selection = item['selection']
    for fact in artifact.get('facts', []):
        if (type(fact.get('rowIndex')) is not int or selection['captureRef'] not in fact.get('captureRefs', [])
                or fact.get('stepId') != selection['stepId'] or fact.get('batchId') != selection['batchId']
                or fact.get('columnName') not in selection['columnNames']):
            continue
        for membership in fact.get('inputMemberships', []):
            if membership.get('inputRef') != item.get('inputRef') or membership.get('inputRole') != 'PRIMARY':
                continue
            for key in (fact['factId'], membership.get('memberRef')):
                if key:
                    aliases.setdefault(key, set()).add(fact['rowIndex'])
    refs = {key for o in objectives for key in o['factRefs']}
    if any(len(aliases.get(key, ())) != 1 for key in refs):
        return None
    rows = sorted(set.union(*(aliases[key] for key in refs)))
    if not item.get('rowCount') or len(rows) >= item['rowCount']:
        return None
    inherited = [s for s in turn.state.get('inheritedScope', {}).get('selections', [])
                 if s.get('role', 'PRIMARY') == 'PRIMARY' and s.get('batchId')]
    if not inherited:
        return None
    source = turn.service.store.get_source_view(turn.service.owner, ref)
    try:
        cohorts = [s for s in register_selections(turn, inherited) if s.get('rowCount')]
        if len(cohorts) == 1 and match_members(turn, source, cohorts[0]).get('rowIndices') == rows:
            return item['inputRef'], rows
    except AnalysisError:
        # Distinct or unproven value domains do not establish a population identity.
        pass
    return None


def remember_subject(turn, status):
    """仅在最终交付通过后替换主体，失败、中途查询和参考数据不覆盖上轮主体。"""
    if status.get('status') not in ('DIRECT', 'READY', 'PARTIAL'):
        return
    if not (status.get('analysisRef') or turn.state.get('queryCaptureRefs') or turn.state.get('adoptedInputs')
            or turn.state.get('queryResultRefs') or turn.state.get('selectedContextRefs')):
        return
    from .conversation_context import result_subject, save_context
    from .form_history import remember as remember_forms
    adopted = turn.state.get('adoptedInputs') or []
    partial_analysis = (turn.state.get('mode') == 'ANALYSIS' and status.get('status') == 'PARTIAL'
                        and not status.get('analysisRef') and any(item.get('role') == 'PRIMARY' for item in adopted))
    selected_results = None if partial_analysis else result_subject(turn)
    if selected_results is not None and not status.get('analysisRef'):
        turn.state['resolvedSubjectScope'] = selected_results
        _remember_sources(turn, selected_results.get('selections', []))
        remember_forms(turn)
        save_context(turn.state, status['status'])
        return
    # A DIRECT query may adopt the old source to establish its context, then
    # deliver a different reviewed population. Freeze that actual answer below;
    # the earlier adoption is the query base, not the delivered result.
    answer_subject = None
    if not partial_analysis and not status.get('analysisRef') and turn.state.get('queryCaptureRefs'):
        from .query_subject import remembered_subject
        answer_subject = remembered_subject(turn)
    has_query_subject = bool(answer_subject and (answer_subject.get('selections') or answer_subject.get('candidateCount')))
    # A partial analysis can deliver source data without publishing a document.
    # Its confirmed roles still identify the subjects of a follow-up. DIRECT
    # queries continue to inherit the population actually returned to the user.
    if adopted and (status.get('analysisRef') or partial_analysis or not has_query_subject):
        selections = [deepcopy(item['selection']) for item in turn.state['adoptedInputs']]
        captures = list(dict.fromkeys(item['captureRef'] for item in selections))
        if status.get('analysisRef'):
            artifact = turn.service.store.get_analysis(turn.service.owner, status['analysisRef'])
            captures = list(dict.fromkeys(captures + artifact['captureRefs']))
            subset = _confirmed_primary_rows(turn, artifact, turn.state['adoptedInputs'])
            if subset:
                input_ref, rows = subset
                for selection in selections:
                    if selection.get('inputRef') == input_ref:
                        selection['rowIndices'] = rows
                _remember_sources(turn, selections)
                selections = [deepcopy(item['selection']) for item in turn.state['adoptedInputs']]
        turn.state['resolvedSubjectScope'] = {'scopeRef': 'scope_' + digest(selections)[:24],
            'selections': selections, 'captureRefs': captures,
            'inputSetVersion': turn.state['inputSetVersion'], 'analysisRef': status.get('analysisRef')}
        remember_forms(turn)
        save_context(turn.state, status['status'])
        return
    selectors, artifact = [], None
    if status.get('analysisRef'):
        artifact = turn.service.store.get_analysis(turn.service.owner, status['analysisRef'])
        plan_sources = [item for item in artifact.get('plan', {}).get('selections', [])
                        if item.get('role', 'PRIMARY') == 'PRIMARY']
        members = set(artifact.get('scope', {}).get('members', []))
        primary = [fact for fact in artifact.get('facts', []) if fact.get('inputRole', 'PRIMARY') == 'PRIMARY'
                   and (not members or fact.get('objectId') in members)]
        # 未使用 role 的旧式选择器也可能携带 referenceMembers，按实际主体事实冻结。
        for selection, _, table, _ in _tables(turn, [s for s in plan_sources if s.get('batchId')]):
            facts = [fact for fact in primary if selection['captureRef'] in fact.get('captureRefs', [])
                     and fact.get('stepId') == selection['stepId'] and fact.get('batchId') == selection['batchId']]
            if not facts:
                continue
            selected = deepcopy(selection)
            selected['columnNames'] = list(dict.fromkeys(fact['columnName'] for fact in facts))
            rows = sorted({fact['rowIndex'] for fact in facts})
            if len(rows) != table['data']['rowCount']:
                selected['rowIndices'] = rows
            else:
                selected.pop('rowIndices', None)
            selectors.append(selected)
        # A form may supply all primary facts as cells. Freeze the cells used
        # in this report, so its next question can select their actual source.
        if any(s.get('cellKeys') for s in plan_sources):
            from .source_views import report_form_selections
            selectors.extend(report_form_selections(artifact))
    else:
        from .query_subject import remembered_subject
        answer_subject = answer_subject or remembered_subject(turn)
        selectors = answer_subject['selections']
    if selectors:
        turn.state['resolvedSubjectScope'] = {'scopeRef': 'scope_' + digest(selectors)[:24], 'selections': selectors}
        if artifact is None:
            turn.state['resolvedSubjectScope'].update({key: deepcopy(answer_subject[key]) for key in
                ('basis', 'boundary') if key in answer_subject})
    elif artifact is None and answer_subject.get('candidateCount', 0) > 0:
        turn.state['resolvedSubjectScope'] = deepcopy(answer_subject)
    elif turn.state.get('followupContext', {}).get('mode', 'CONTINUE') == 'CONTINUE':
        turn.state['resolvedSubjectScope'] = deepcopy(turn.state.get('inheritedScope', {}))
    else:
        turn.state['resolvedSubjectScope'] = {}
    # 非批量表展开同样保留成功的来源身份；没有批量选择器不表示没有业务上下文。
    scope = turn.state['resolvedSubjectScope']
    if not selectors and not turn.state.get('queryCaptureRefs') and turn.state.get('inheritedScope'):
        # 纯历史追问没有新回执，不能因此把来源身份清空；实际子集由本轮意图和交付预览表明。
        scope = deepcopy(turn.state['inheritedScope'])
        scope.update(basis='INHERITED_SOURCE',
                     boundary='这是复用结果的来源范围上界；本次实际筛选结果以已交付内容和当前意图为准，不能据此扩回全集。')
        from .conversation_context import evidence_turn, selected_contexts
        contexts = selected_contexts(turn.state)
        if len(contexts) == 1:
            # 纯文字追问也延续原报告的来源，避免再追问构成时只剩概览数据。
            scope['captureRefs'] = list(dict.fromkeys(scope.get('captureRefs', [])
                + evidence_turn(turn).state.get('queryCaptureRefs', [])))
            if contexts[0].get('analysisRef'):
                scope['analysisRef'] = contexts[0]['analysisRef']
        turn.state['resolvedSubjectScope'] = scope
    if not scope.get('selections') and turn.state.get('queryCaptureRefs'):
        scope.update(captureRefs=list(dict.fromkeys(turn.state['queryCaptureRefs'])),
                     analysisRef=status.get('analysisRef'), basis=scope.get('basis', 'SOURCE_CONTEXT'))
    if artifact is not None:
        # 批量选择器只描述主体范围，不能代替报告使用的全部来源。
        # 恢复旧报告可能没有新取数，同样保留构成表等回执供下一轮复用。
        scope['captureRefs'] = list(dict.fromkeys(scope.get('captureRefs', []) + artifact.get('captureRefs', [])))
        scope['analysisRef'] = status['analysisRef']
    _remember_sources(turn, scope.get('selections', []))
    remember_forms(turn)
    save_context(turn.state, status['status'])


def _remember_sources(turn, selections):
    """Index the actually delivered selection, including filtered subsets and roles."""
    from .source_views import register_selections, select, input_version
    choices = []
    for selection in selections:
        for source in register_selections(turn, [selection]):
            choice = {'sourceRef': source['sourceRef'], 'role': selection.get('role', 'PRIMARY')}
            if choice not in choices:
                choices.append(choice)
    if choices:
        inputs = select(turn, choices)
        turn.service.store.pin_source_views(turn.service.owner, [item['sourceRef'] for item in inputs])
        version = input_version(turn, inputs)
        turn.state.update(adoptedInputs=inputs, inputSetVersion=version)
    else:
        turn.state.pop('adoptedInputs', None)
        turn.state.pop('inputSetVersion', None)


@receipt_read_scope()
def review_context(turn):
    """审查沿用已有调用；仅补充小型条件摘要，不把大表成员重复装进提示词。"""
    from .condition_context import review_system_scope
    protected = review_system_scope(turn.state)
    actual = turn.state.get('conditionEffectiveScopes', {})
    if actual:
        # The policy and original request remain in immutable captures. Review
        # the effective business scopes, not whether the host should relax history.
        scopes = {digest(scope): scope for ref in turn.state.get('queryCaptureRefs', [])
                  for scope in actual.get(ref, [])}
        return {'effectiveScopes': list(scopes.values()), **protected}
    if not (turn.state.get('selectedContextRefs') or turn.state.get('historyReferences') or turn.state.get('adoptedInputs')):
        return {'context': turn.state.get('followupContext', {}), **protected,
                'scopeEdits': deepcopy(turn.state.get('scopeEdits', [])),
                'intentDecisions': deepcopy(turn.state.get('intentDecisions', {}))}
    summaries = []
    for selection, capture, table, rows in _inherited_tables(turn, turn.state.get('inheritedScope', {}).get('selections', [])):
        query = _query(capture, selection['stepId'])
        summaries.append({'captureRef': selection['captureRef'], 'batchId': table['batchId'],
                          'scope': {key: query[key] for key in ('batchDimensions', 'periodRequest', 'resultWhere', 'having') if key in query},
                          'selectedRowCount': len(rows) if rows is not None else table['data']['rowCount'],
                          'selectedRowsOnly': rows is not None})
    from .conversation_context import selected_contexts
    from .scope_changes import presentation_summary
    inherited = turn.state.get('inheritedScope', {})
    return {'context': turn.state.get('followupContext', {}), 'inheritedSubject': summaries,
            **protected,
            'scopeEdits': deepcopy(turn.state.get('scopeEdits', [])),
            'adoptedInputs': [{key: deepcopy(value) for key, value in item.items() if key != 'selection'}
                              for item in turn.state.get('adoptedInputs', [])],
            'inputSetVersion': turn.state.get('inputSetVersion'),
            'intentSummary': presentation_summary(turn.state),
            'intentDecisions': deepcopy(turn.state.get('intentDecisions', {})),
            'selectedContexts': selected_contexts(turn.state),
            **({'resultSubject': {key: deepcopy(inherited[key]) for key in ('basis', 'resultRefs', 'outputs', 'boundary') if key in inherited}}
               if inherited.get('basis') == 'SELECTED_RESULTS' else {}),
            'appliedInheritanceCount': len(turn.state.get('scopeApplications', [])),
            **({'unavailable': turn.state['inheritedScopeUnavailable']} if turn.state.get('inheritedScopeUnavailable') else {})}

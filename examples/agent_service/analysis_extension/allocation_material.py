"""Prepare the quota and actual operands for a revision of a verified monthly allocation."""
import re
from collections import defaultdict

from .allocation_evidence import annual_scope, plan_for_reference, reference_scene, same_reference_window, scene_at, history_coordinate, matches_scenario, requested_allocation_history, requested_allocation_places
from .input_state import require_unchanged, snapshot
from .models import AnalysisError, digest
from .query_contract import model_arguments


def legacy_scene_spec(window):
    # Structured plans bind a separate scenario on every reference month.
    return {} if 'periodScenarios' in window else {'historyScenario': 'ACTUAL'}


def source_selections(rows, dimension):
    """Point back to the exact selected batch rows or form cells in the captured response."""
    groups = {}
    for row in rows:
        cap = row.get('captureRef') or (row.get('captureRefs') or [None])[0]
        if not cap or not row.get('stepId'):
            return []
        if row.get('batchId') and row.get('columnName') and isinstance(row.get('rowIndex'), int):
            part = {'batchId': row['batchId'], 'columnNames': [row['columnName']]}
            field, position = 'rowIndices', row['rowIndex']
        elif row.get('observationId') and row.get('cellKey'):
            part = {'observationId': row['observationId'], 'grain': [dimension]}
            field, position = 'cellKeys', row['cellKey']
        else:
            return []
        selection = dict(captureRef=cap, stepId=row['stepId'], **part)
        group = groups.setdefault(digest(selection), {**selection, field: []})
        if position not in group[field]:
            group[field].append(position)
    return list(groups.values())


def _matched_periods(rows, quotas, dimension, periods, scene, history_dims=None):
    wanted = {r['dimensions'][dimension]: history_coordinate(r, history_dims) for r in quotas}
    matched = defaultdict(dict)
    for row in rows:
        dims = row.get('dimensions') or {}
        member, period = dims.get(dimension), dims.get('DATATIME')
        if (member not in wanted or period not in periods or not matches_scenario(row, scene_at(scene, period))
                or history_coordinate(row) != wanted[member]):
            continue
        if row.get('valueState') not in ('PRESENT', 'NO_VALUE', 'NO_DATA', 'NULL'):
            continue
        if (row['valueState'] == 'PRESENT') != (row.get('value') is not None):
            continue
        matched[member, period][row['factId']] = row
    return matched


def current_actuals(rows, quotas, dimension, periods, scene, history_dims=None):
    matched = _matched_periods(rows, quotas, dimension, periods, scene, history_dims)
    expected = len({r['dimensions'][dimension] for r in quotas}) * len(periods)
    if len(matched) != expected or any(len(v) != 1 for v in matched.values()):
        raise AnalysisError('ALLOCATION_SOURCE_COVERAGE', '取数回执尚未唯一覆盖各分项和所选时期。',
                            {'expected': expected, 'observed': len(matched)})
    return [next(iter(records.values())) for records in matched.values()]


def named_operand_selections(service, captures, scope):
    """Select a fully observed named quota/history matrix from the user's chosen captures."""
    from .adapters.budget_v2 import receipt_from_capture
    from .allocation_evidence import annual_member_names, quota_unit
    from .prepared_inputs import prepared_forms
    state = service.turn.state
    window = state.get('allocationHistory') or {}
    names = set(window.get('requestedMembers') or ())
    dim = scope.get('memberDimension')
    if (not dim or not names or not window.get('quotaYear') or 'periods' not in window
            or not captures
            or any(scope.get(k) for k in ('members','referenceMembers','excludedMembers'))):
        return None
    annual_period = window['quotaYear'] + 'N0001'
    periods = set(window['periods'])
    quotas, actuals, support, shapes = [], [], [], set()
    balance_periods = {code[:4] + "N0001" for code in window.get("forecastBalancePeriods", {})}
    for cap in captures.values():
        if service.sources.for_capture(cap).adapter_id != 'budget-v2':
            return None
        receipt = receipt_from_capture(cap)
        if receipt.get('status') != 'SUCCEEDED' or receipt.get('data', {}).get('complete') is not True:
            return None
        forms = list(prepared_forms(cap))
        if forms:
            if len(forms) != 1:
                return None
            step, form, _, obs = forms[0]
            prepared = form['preparation']
            if not prepared.get('targetKeysComplete'):
                return None
            selection = dict(stepId=step, observationId=obs['observationId'], cellKeys=prepared['targetKeys'])
            keys = set(prepared['targetKeys'])
            rows = (v for v in service.sources.catalog(cap, dim, grid_selection=selection)
                    if v.get('stepId') == step and v.get('observationId') == obs['observationId']
                    and v.get('cellKey') in keys)
        else:
            rows = (v for v in service.sources.catalog(cap, dim) if v.get('batchId'))
        for raw in rows:
            dims = {**raw.get('effectiveDimensions', {}), **raw['dimensions']}
            row = {**raw, 'dimensions':dims}
            code = dims.get(dim)
            if not code or not ({code, annual_member_names([row], dim).get(code)} & names):
                continue
            if dims.get('DATATIME') == annual_period and matches_scenario(row, window.get('annualScenario', 'BUDGET')):
                quotas.append(row)
            elif dims.get('DATATIME') in periods and matches_scenario(row, scene_at(reference_scene(window), dims.get('DATATIME'))):
                actuals.append(row)
            elif dims.get('DATATIME') in balance_periods and matches_scenario(row, 'FORECAST'):
                support.append(row)
            else:
                continue
            binding, measure, fixed = history_coordinate(row)
            ctx = row.get('context') or {}
            if not all((binding, measure, ctx.get('sourceId'), ctx.get('snapshotId'))):
                return None
            shapes.add((ctx['sourceId'], ctx['snapshotId'], binding, measure, quota_unit(row),
                        str(row.get('scale') or 1),
                        tuple(sorted((k,v) for k,v in fixed.items() if k != dim))))
    labels = annual_member_names(quotas, dim)
    if (len(shapes) != 1 or len(quotas) != len(names) or len(labels) != len(names)
            or names - set(labels) - set(labels.values()) or any(v.get('valueState') != 'PRESENT' for v in quotas)):
        return None
    try:
        covered = current_actuals(actuals, quotas, dim, window['periods'], reference_scene(window), window.get('historyDimensions'))
    except AnalysisError:
        return None
    selected = []
    for rows, role in ((quotas, 'PRIMARY'), ([*covered, *support], 'REFERENCE')):
        if not rows and role == 'REFERENCE' and not periods:
            continue
        parts = source_selections(rows, dim)
        if not parts:
            return None
        selected.extend({**part, 'role':role} for part in parts)
    if {item['captureRef'] for item in selected} == set(captures):
        return selected


def history_plan_recovery(service, artifact, window):
    """Offer a runnable plan for an explicitly selected fee with fully observed historical months."""
    state = service.turn.state
    name = (state.get('queryIntent') or {}).get('metric')
    if not name or window.get('componentQuotas') or not (window.get('plans') or window.get('requiredMethod') == 'HISTORY_SHARE') or not window.get('quotaYear'):
        return None
    rows = artifact.get('facts', ())
    quotas = [r for r in rows if r.get('valueState') == 'PRESENT'
              and matches_scenario(r, window.get('annualScenario', 'BUDGET'))
              and (r['dimensions'].get('DATATIME') or '')[:5] == window['quotaYear'] + 'N']
    if len(quotas) != 1 or (window.get('requestedMembers') and set(window['requestedMembers']) != {name}):
        return None
    quota = quotas[0]
    axes = [axis for axis, label in (quota.get('dimensionNames') or {}).items()
            if label == name and axis in quota['dimensions'] and axis not in ('DATATIME','MD_SCENE')]
    if len(axes) != 1:
        return None
    dimension, = axes
    from .allocation_evidence import allocation_places
    from .monthly_plan import compile_plan
    from .python_analysis import input_record
    spec = {**suggested_method(window), 'annualPeriod':quota['dimensions']['DATATIME'], 'annualScenario':window.get('annualScenario', 'BUDGET'),
            'memberDimension':dimension, 'members':[quota['dimensions'][dimension]], **legacy_scene_spec(window),
            'places':allocation_places(quotas, window, requested_allocation_places(state.get('request','')))}
    try:
        observed = current_actuals(rows, quotas, dimension, window['periods'], reference_scene(window), window.get('historyDimensions'))
        compile_plan(spec, window, [input_record(r['factId'], r) for r in [quota, *observed]])
    except AnalysisError:
        return None
    from .prepared_inputs import freeze_input_set
    inputs = freeze_input_set(service, artifact, examples=0)
    return {'tool':'AnalysisPython','inputSetRef':inputs['inputSetRef'],'monthlyPlan':spec,
            'requestKey':'monthly-plan-'+digest([inputs['inputSetRef'],spec])[:20],
            'purpose':'按所选历史数据与年度预算编制逐月建议','answerOutputs':['monthly_plan']}


def suggested_method(window):
    plans = window.get('plans') or []
    if len(plans) == 1:
        return {'method': plans[0]['method'], 'planId': plans[0]['id']}
    return {'method': window.get('requiredMethod') or 'GUIDED'}


def component_history_plans(service, artifact, window, input_set_ref=None):
    """Offer the direct annual components proved by the selected business form as one calculation choice."""
    from .allocation_evidence import allocation_places, annual_member_names
    from .monthly_plan import compile_plan, selected_quotas
    from .python_analysis import input_record
    if (not window or not (window.get('plans') or window.get('requiredMethod') == 'HISTORY_SHARE') or not window.get('quotaYear')
            or any(r.get('allocationEvidence') for r in artifact.get('derivedValues', ()))):
        return []
    known = {r['factId']: r for r in artifact.get('facts', ())}
    annual = [r for r in known.values() if r.get('valueState') == 'PRESENT'
              and matches_scenario(r, window.get('annualScenario', 'BUDGET'))
              and (r['dimensions'].get('DATATIME') or '').startswith(window['quotaYear'] + 'N')]
    if not annual:
        return []
    origins = {r['factId'] for r in annual}
    groups = []
    for value in artifact.get('derivedValues', ()):
        trace = value.get('formulaTrace') or {}
        root = known.get(trace.get('targetFactRef'))
        if not root or root['factId'] not in origins or trace.get('structureComplete') is False:
            continue
        node = next((n for n in trace.get('nodes', ()) if n.get('factRef') == root['factId']), {})
        ids = [edge.get('factRef') for edge in node.get('dependencies', ())]
        if not ids or len(set(ids)) != len(ids) or not set(ids) <= origins:
            continue
        children = [known[ref] for ref in ids]
        varying = {k for row in children for k in row['dimensions'].keys() | root['dimensions'].keys()
                   if row['dimensions'].get(k) != root['dimensions'].get(k)}
        if len(varying) != 1 or varying & {'MD_SCENE','DATATIME','MD_ORG','MD_CURRENCY','MD_STAGE','MD_MGRVER'}:
            continue
        dim, = varying
        groups.append((dim, children, (root.get('dimensionNames') or {}).get(dim) or root['dimensions'].get(dim)))
    requested = set(window.get('requestedMembers') or [])
    if requested:
        # An explicit list is also usable when its annual quotas arrived directly as batch rows.
        for dim in {k for r in annual for k in r['dimensions']} - {'MD_SCENE','DATATIME','MD_ORG','MD_CURRENCY','MD_STAGE','MD_MGRVER'}:
            names = annual_member_names(annual, dim)
            matches = [r for r in annual if r['dimensions'].get(dim) in names and
                       (r['dimensions'][dim] in requested or names[r['dimensions'][dim]] in requested)]
            if matches:
                groups.append((dim, matches, None))
    if not groups:
        return []
    records = [input_record(r['factId'], r) for r in known.values()]
    offered = {}
    for dimension, rows, parent in groups:
        names = annual_member_names(rows, dimension)
        members = [m for m,label in names.items() if not requested or m in requested or label in requested]
        if not members or requested - set(members) - {names[m] for m in members}:
            continue
        chosen = [r for r in rows if r['dimensions'].get(dimension) in members]
        def identity(row):
            ctx = row.get('context') or {}
            binding, measure, dims = history_coordinate(row)
            return (binding, measure, ctx.get('sourceId'), ctx.get('snapshotId'),
                    tuple(sorted((k,v) for k,v in dims.items() if k != dimension)), row['dimensions']['DATATIME'])
        if len({identity(r) for r in chosen}) != 1:
            continue
        spec = {**suggested_method(window), 'annualPeriod':chosen[0]['dimensions']['DATATIME'],
                'annualScenario':window.get('annualScenario', 'BUDGET'), 'memberDimension':dimension, 'members':members, **legacy_scene_spec(window)}
        try:
            _, quotas = selected_quotas(spec, records)
            spec['places'] = allocation_places(quotas.values(), window, requested_allocation_places(service.turn.state.get('request','')))
            compile_plan(spec, window, records)
        except AnalysisError as error:
            if not (error.details or {}).get('missingPeriods'):
                continue
            status = 'NEEDS_HISTORY'
        else:
            status = 'READY'
        if not input_set_ref:
            from .prepared_inputs import freeze_input_set
            input_set_ref = freeze_input_set(service, artifact, examples=0)['inputSetRef']
        key = digest([input_set_ref,dimension,sorted(members),window['periods'],reference_scene(window)])
        if key in offered:
            continue
        offered[key] = {'sourceParent':parent,'members':{m:names[m] for m in members},'historyStatus':status,
                        'calculation':{'tool':'AnalysisPython','inputSetRef':input_set_ref,'monthlyPlan':spec,
                            'purpose':'按各分项自己的历史数据编制逐月建议','requestKey':'monthly-plan-'+key[:20],
                            'answerOutputs':['monthly_plan']}}
    return list(offered.values())


def publication_plan_guidance(service, artifact, window):
    window = component_quota_window(artifact, window, service.turn.state.get('queryIntent'))
    choices = component_history_plans(service, artifact, window)
    if choices:
        return {'requiredInput':'MONTHLY_PLAN', 'monthlyPlanOptions':choices,
                'next':'已核对列示分项的年度额度。依本轮范围选择对应 calculation。有待取的历史月份时，工具会按原坐标和指定情景准备回执并返回采用步骤。'}
    if recovery := history_plan_recovery(service, artifact, window):
        return {'requiredInput':'MONTHLY_PLAN', 'requiresSourceQuery':False, 'recovery':recovery,
                'next':'年度额度和历史各月均有回执。按所选历史编制；历史全零或为空时可给出建议并交代依据。'}
    for ready in service.turn.state.get('allocationRevisionSources', {}).values():
        if (artifact.get('analysisRef') and ready.get('originAnalysisRef') == artifact['analysisRef']
                and ready.get('monthlyPlan') and ready['historyPeriod'] == window.get('quote')
                and ready.get('periodScenarios', {}) == window.get('periodScenarios', {})):
            return {'requiredInput':'MONTHLY_PLAN','requiresSourceQuery':False,'allocationInputs':ready,
                    'next':'目标年度额度及历史月份已从预算服务取得。使用 AnalysisTask.declare 采用所列 subjectSources，'
                           '再以返回的 inputSetRef 和 monthlyPlan 编制。'}
    if retry := annual_component_request(artifact, window, service.turn.state.get('queryIntent')):
        return {'requiredInput':'ANNUAL_QUOTAS','budgetQuery':model_arguments(retry),
                'next':'可沿同表已识别的分项读取目标年度的预算额度，再按各项自身的历史编制。'}
    return {}


def member_draft(names, quote, scenario, org):
    targets = [{'id': f'item{i}', 'businessPhrases': [{'text': name, 'sourceText': name}], **({'periodText': quote} if quote else {})}
               for i, name in enumerate(names, 1)]
    draft = {'targets': targets, 'sharedConditions': [{'text': scenario, 'sourceText': scenario}]}
    if org:
        draft['dimensionScopes'] = [{'id': 'org', 'targetIds': [t['id'] for t in targets],
                                     'dimensionHint': '组织机构', 'sourceText': org,
                                     'selector': {'type': 'VALUES', 'members': [org]}}]
    return draft


def allocation_parent(window, intent):
    """A list of independently budgeted rows cannot also identify their aggregate."""
    parent = intent.get('metric')
    members = window.get('requestedMembers') or []
    if parent and len(members) > 1 and parent not in members:
        terms = [part.strip() for part in re.split(r'[、,，;；]', parent)]
        if len(terms) > 1 and set(terms) == set(members):
            raise AnalysisError('ALLOCATION_SUBJECT_IS_MEMBER_LIST',
                '这些分项已经分别登记。请重新声明：原问另有总科目时，intent.metric 只填该总科目原词；仅问各分项时省略 metric。保留年度额度、历史时期和分项要求。',
                {'nextTool': 'AnalysisTask', 'field': 'intent.metric', 'requestedMembers': members})
    return parent


def allocation_query_intent(state):
    """Use a receipt-backed member as the lookup term when the conversation retained its qualified label."""
    from .budget_dimensions import SYSTEM_DIMENSIONS
    from .scope_changes import qualified_member_caption
    intent = state.get('queryIntent') or {}
    caption = intent.get('metric')
    question = state.get('request', '')
    if not caption or caption in question:
        return intent
    matches = set()
    for record in state.get('inheritedDimensionScopes', ()):
        draft = record.get('draft') or {}
        selector = draft.get('selector') or {}
        if (record.get('ambiguousScope') or draft.get('targetIds') or not record.get('conditionId') or not record.get('confirmedSource')
                or set(selector) != {'type', 'members'} or selector['type'] != 'VALUES' or len(selector['members']) != 1):
            continue
        member = selector['members'][0]
        if not member or member not in question or not any(
                qualified_member_caption(caption, qualifier, member) for qualifier in (draft.get('dimensionHint'), intent.get('form'))):
            continue
        for binding in record.get('bindings', ()):
            axis = binding.get('dimCode') or binding.get('dimensionCode')
            values = (binding.get('condition') or {}).get('values') or []
            if axis and axis not in SYSTEM_DIMENSIONS and binding.get('valueDomain') and len(values) == 1:
                matches.add((member, axis, binding.get('valueDomain'), values[0]))
    return {**intent, 'metric': next(iter(matches))[0]} if len(matches) == 1 else intent


def named_plan_requests(question, window, intent):
    """Build the quota and dated actual reads for the chosen metric or its requested members."""
    names, year = window.get('requestedMembers'), window.get('quotaYear')
    parent = allocation_parent(window, intent)
    structured = 'referencePeriods' in window
    if not year or (not structured and names and not all(name in question for name in names)):
        return []
    if not names:
        if not parent or (not structured and parent not in question):
            return []
        if not window.get('componentQuotas'):
            if not window.get('plans'):
                return []
            # A plan for one named amount keeps that same member on both operands.
            names = [parent]
    year_text = re.search(r'(?<!\d)' + re.escape(year) + r'\s*年', question)
    if (not structured and not year_text) or not (window.get('plans') or window['quote'] in question):
        return []
    forms = set(re.findall(r'《([^《》]+)》', question))
    form = (intent.get('form') or '').strip('《》') or (forms.pop() if len(forms) == 1 else None)
    org = intent.get('population')
    org = org if org and (structured or org in question) else None
    common = {'formNames': [form]} if form and (structured or form in question) else {}
    from .dimension_scopes import scenario_name
    from .query_comparison import _calendar_caption
    quota_caption = year_text[0] if year_text else None
    def scene_label(value):
        caption = scenario_name(value)
        return caption if caption in question and value not in question else value

    quota_scene = scene_label(window.get('annualScenario', '预算'))
    annual = {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': int(year)}}
    if not names:
        return [model_arguments({'contractVersion': '2.0', 'scope': {**common, 'periodRequest': annual},
                                 'groupBy': [], 'intentDraft': member_draft([parent], quota_caption, quota_scene, org)})]
    # A separately declared parent is useful for reconciliation and may occur in the
    # native vocabulary. Keep it out of the requested members used for allocation.
    if parent and parent in question and parent not in names:
        names = [parent, *names]
    def month(code):
        return {'type': 'MONTH', 'year': int(code[:4]), 'period': int(code[5:])}
    periods = window['periods']
    scenes = reference_scene(window, '实际')
    groups = []
    for p in periods:
        if (not groups or groups[-1][-1][:4] != p[:4] or int(groups[-1][-1][5:])+1 != int(p[5:])
                or scene_at(scenes, groups[-1][-1]) != scene_at(scenes, p)):
            groups.append([])
        groups[-1].append(p)
    reads = [(quota_caption, quota_scene, annual)]
    for slots in groups:
        start, end = month(slots[0]), month(slots[-1])
        label = window['quote'] if len(groups) == 1 else f"{start['year']}年"
        if structured:
            # A shared quote such as two elided years is not an individual period address.
            label = next((s.get('periodText') for s in window['referencePeriods']
                          if s.get('periodText') and s['periodRequest'] == {'kind':'RANGE','start':start,'end':end}
                          and sum(other.get('periodText') == s['periodText'] for other in window['referencePeriods']) == 1), None)
        scene = scene_label(scene_at(scenes, slots[0]))
        reads.append((_calendar_caption(label, scene, question), scene, {'kind': 'RANGE', 'start': start, 'end': end}))
    from .budget_period_selection import source_period_text
    balance_years = {code[:4] for code in window.get('forecastBalancePeriods', {})}
    for y in sorted(balance_years):
        calendar = {'kind':'PERIOD', 'start':{'type':'YEAR', 'year':int(y)}}
        reads.append((source_period_text(y + '年', question), scene_label('FORECAST'), calendar))
    return [model_arguments({'contractVersion': '2.0', 'scope': {**common, 'periodRequest': period},
             'intentDraft': member_draft(names, quote, scene, org),
             **({'groupBy':[]} if period['kind'] == 'PERIOD' else {})})
            for quote, scene, period in reads]



def _member_request(quotas, names, quote, periods, scenario, intent=None):
    common = set()
    for row in quotas:
        code = (row.get('dimensions') or {}).get('MD_ORG')
        caption = (row.get('dimensionNames') or {}).get('MD_ORG') or code or ''
        parts = caption.split(maxsplit=1)
        org = parts[1] if len(parts) == 2 and parts[0] == code else caption
        context = row.get('context') or {}
        common.add((row.get('taskName'), row.get('formName'), code, org,
                    context.get('sourceId'), context.get('snapshotId')))
    if len(common) != 1 or len(set(names)) != len(names) or not all(names):
        return
    task, form, code, org, source, snapshot_id = common.pop()
    if not all((form, org, source, snapshot_id)):
        return
    intent = intent or {}
    def label(name):
        return str(intent.get(name) or '').strip().strip('《》')
    population = label('population')
    org_names = {org, code, f'{code} {org}'} if code else {org}
    if ((population and population not in org_names) or label('form') not in ('', form)
            or label('task') not in ('', task, form)):
        return
    return ({'sourceId': source, 'snapshotId': snapshot_id},
            {'contractVersion': '2.0', 'purpose': 'QUERY', 'selection': 'CELLS',
             'question': f'查询{org}在{task or ""}《{form}》中的{quote}{scenario}，分项为' + '、'.join(names),
             'scope': {'formNames': [form], **({'taskNames': [task]} if task else {}),
                       'periodRequest': periods},
             **({'groupBy':[]} if periods['kind'] == 'PERIOD' and periods['start']['type'] == 'YEAR' else {}),
             'intentDraft': member_draft(names, quote, scenario, org)})


def history_request(quotas, names, window, intent=None):
    def month(code):
        return {'type': 'MONTH', 'year': int(code[:4]), 'period': int(code[5:])}
    periods = {'kind': 'RANGE', 'start': month(window['periods'][0]), 'end': month(window['periods'][-1])}
    scene = scene_at(reference_scene(window, '实际数'), window['periods'][0])
    return _member_request(quotas, names, window['quote'], periods, scene, intent)


def historical_component_basis(artifact, window, intent):
    """Locate direct members on the requested historical form, retaining their dated source rows."""
    return _component_basis(artifact, window, intent, window.get('periods', ()), reference_scene(window))


def _component_basis(artifact, window, intent, periods, scene):
    from .allocation_evidence import annual_member_names
    if not window.get('quotaYear') or not periods or not (intent or {}).get('metric'):
        return
    facts = {r['factId']: r for r in artifact.get('facts', ())}
    member_groups = {}
    for value in artifact.get('derivedValues', ()):
        trace = value.get('formulaTrace') or {}
        root = facts.get(trace.get('targetFactRef'))
        if not root or trace.get('structureComplete') is not True:
            continue
        dims = root.get('dimensions') or {}
        if dims.get('DATATIME') not in periods or not matches_scenario(root, scene_at(scene, dims.get("DATATIME"))):
            continue
        node = next((n for n in trace.get('nodes', ()) if n.get('factRef') == root['factId']), {})
        children = [facts.get(edge.get('factRef')) for edge in node.get('dependencies', ())]
        if not children or not all(children):
            continue
        varying = {k for row in children for k in dims.keys() | row['dimensions'].keys()
                   if dims.get(k) != row['dimensions'].get(k)}
        if len(varying) != 1 or varying & {'DATATIME','MD_SCENE','MD_ORG','MD_CURRENCY','MD_MGRVER','MD_STAGE'}:
            continue
        axis, = varying
        if intent['metric'] not in {dims.get(axis), (root.get('dimensionNames') or {}).get(axis)}:
            continue
        names = annual_member_names(children, axis)
        if (len(names) != len(children) or len(set(names.values())) != len(children)
                or any(member == name for member, name in names.items())):
            continue
        selected = set(window.get('requestedMembers') or ())
        if selected:
            names = {m:n for m,n in names.items() if m in selected or n in selected}
            if len(names) != len(selected):
                continue
            children = [r for r in children if r['dimensions'][axis] in names]
        year = int(window['quotaYear'])
        draft = _member_request([root,*children], list(names.values()), f'{year}年',
                                {'kind':'PERIOD','start':{'type':'YEAR','year':year}}, window.get('annualScenario', '预算数'), intent)
        if not draft:
            continue
        context, query = draft
        shape = history_coordinate(root)
        if any(history_coordinate(child)[:2] != shape[:2] for child in children):
            continue
        key = digest([context, shape, axis, sorted(names.items())])
        group = member_groups.setdefault(key, {'axis':axis,'names':names,'children':children,
                                               'context':context,'query':query,'observations':{}})
        group['observations'].update((r['factId'], r) for r in children)
    if len(member_groups) == 1:
        return next(iter(member_groups.values()))


def component_quota_window(artifact, window, intent=None):
    """Resolve a request for each component's quota from the form, keeping the year of the quota read."""
    if not window.get('componentQuotas') or not window.get('quotaYear') or window.get('requestedMembers'):
        return window
    intent = intent or (artifact.get('computationIntent') or {}).get('queryIntent')
    # The target year's own composition takes precedence if its members changed.
    annual = _component_basis(artifact, window, intent, [window['quotaYear'] + 'N0001'], window.get('annualScenario', 'BUDGET'))
    basis = annual or historical_component_basis(artifact, window, intent)
    if basis:
        return {**window, 'requestedMembers': list(basis['names'].values())}
    return window


def annual_component_request(artifact, window, intent=None):
    """Use direct members of the same historical form as lookup terms; only new annual receipts supply quotas."""
    from .allocation_evidence import annual_member_names
    known = {f['factId']: f for f in artifact.get('facts', [])}
    annual = [f for f in known.values() if ((f.get('dimensions') or {}).get('DATATIME') or '')[4:5] == 'N'
              and matches_scenario(f, window.get('annualScenario', 'BUDGET')) and f.get('valueState') == 'PRESENT']
    annual_periods = {f['dimensions']['DATATIME'] for f in annual}
    quota_year = window.get('quotaYear')
    if basis := historical_component_basis(artifact, window, intent):
        return basis['query']
    if window.get('requestedMembers') and (quota_year or len(annual_periods) == 1):
        year = int(quota_year or next(iter(annual_periods))[:4])
        period = {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': year}}
        request = _member_request(annual, window['requestedMembers'], f'{year}年', period, window.get('annualScenario', '预算数'), intent)
        if request:
            return request[1]
    for value in artifact.get('derivedValues', []):
        trace = value.get('formulaTrace') or {}
        root = known.get(trace.get('targetFactRef'))
        if not root:
            continue
        matched = [f for f in annual if history_coordinate(f) == history_coordinate(root)
                   and f.get('context', {}).get('snapshotId') == root.get('context', {}).get('snapshotId')]
        if len({f['dimensions']['DATATIME'] for f in matched}) != 1:
            continue
        node = next((n for n in trace.get('nodes', []) if n['factRef'] == root['factId']), {})
        children = [known.get(edge.get('factRef')) for edge in node.get('dependencies', [])]
        if not children or not all(children):
            continue
        varying = {k for f in children for k, v in f['dimensions'].items() if v != root['dimensions'].get(k)}
        if len(varying) != 1 or varying & {'MD_SCENE', 'DATATIME'}:
            continue
        dimension = varying.pop()
        names = annual_member_names(children, dimension)
        if any(m == label for m, label in names.items()):
            continue
        year = int(quota_year or matched[0]['dimensions']['DATATIME'][:4])
        specified = {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': year}}
        result = _member_request(matched, list(names.values()), f'{year}年', specified, window.get('annualScenario', '预算数'), intent)
        if result:
            return result[1]


def _quota_parent_locator(facts, metric, year, scene='BUDGET'):
    """Monthly receipts can locate the annual cell, but only the annual receipt supplies its value."""
    from .budget_dimensions import SYSTEM_DIMENSIONS
    from .period_trends import period_code
    annual_period = year + 'N0001'
    def in_budget_year(period):
        return period == annual_period or isinstance(period, str) and period.startswith(year + 'Y') and period_code(period) == period
    rows = [r for r in facts if (r.get('dimensions') or {}).get('MD_SCENE') == scene
            and in_budget_year(r['dimensions'].get('DATATIME'))
            and r.get('valueState') in ('PRESENT', 'NO_DATA', 'NO_VALUE', 'NULL')
            and any(name == metric and axis not in SYSTEM_DIMENSIONS for axis, name in (r.get('dimensionNames') or {}).items())]
    annual = [r for r in rows if r['dimensions']['DATATIME'] == annual_period]
    if annual:
        return annual[0] if len(annual) == 1 and annual[0]['valueState'] == 'PRESENT' else None
    coordinates = {digest([history_coordinate(r), r.get('formName'), r.get('taskName'),
                           (r.get('context') or {}).get('sourceId'), (r.get('context') or {}).get('snapshotId')]) for r in rows}
    if len(coordinates) == 1:
        return rows[0]


async def current_quota_inputs(service, artifact, window):
    """Open the selected annual parent once and take only its direct, same-year form components."""
    from .adapters.budget_v2 import form_rows, receipt_from_capture
    from .allocation_evidence import allocation_places, annual_member_names
    from .formulas import trace_formula
    state = service.turn.state
    intent = allocation_query_intent(state)
    metric, year = intent.get('metric'), window.get('quotaYear')
    if not metric or not year or not window.get('componentQuotas'):
        return
    parent = _quota_parent_locator(artifact.get('facts', ()), metric, year, window.get('annualScenario', 'BUDGET'))
    if not parent:
        return
    annual_dimensions = {**parent['dimensions'], 'DATATIME': year+'N0001'}
    draft = _member_request([parent], [metric], year+'年', {'kind':'PERIOD','start':{'type':'YEAR','year':int(year)}},
                            window.get('annualScenario', '预算数'), intent)
    refs = parent.get('captureRefs') or [parent.get('captureRef')]
    if not draft or not refs[0]:
        return
    key = digest([refs[0], parent['factId'], window['periods'], reference_scene(window), intent])
    known = state.setdefault('quotaFormInputs', {})
    if key in known:
        return known[key]
    expected = snapshot(service)
    origin = service.store.get_capture(service.owner, refs[0])
    context, request = draft
    capture = await service.allocation_reader(service.turn, origin, context, {**request, 'purpose':'PREPARE_MATERIALS'})
    require_unchanged(service, expected)
    receipt = receipt_from_capture(capture)
    if (receipt.get('status') != 'SUCCEEDED' or not receipt.get('data', {}).get('complete')
            or any(receipt.get('context', {}).get(k) != v for k, v in context.items())):
        return
    groups = []
    for step, form in form_rows(receipt):
        graph = form.get('formulaGraph') or {}
        if not graph.get('complete') or not graph.get('targetKeys'):
            continue
        observation = (form.get('runtime', {}).get('observation') or {}).get('observationId')
        selection = {'stepId':step, 'observationId':observation, 'cellKeys':graph['targetKeys'], 'includeFormulaDependencies':True}
        rows = service.sources.catalog(capture, grid_selection=selection)
        cells = [{**r, 'dimensions': {**(r.get('effectiveDimensions') or {}), **r['dimensions']}}
                 for r in rows if r.get('observationId') == observation and r.get('stepId') == step]
        roots = [r for r in cells if r.get('cellKey') in graph['targetKeys']
                 and history_coordinate(r) == history_coordinate(parent) and r['dimensions'] == annual_dimensions]
        if len(roots) != 1 or roots[0].get('valueState') != 'PRESENT':
            continue
        trace = trace_formula(cells, roots[0]['factId'])
        shaped = {'facts':cells, 'derivedValues':[{'formulaTrace':trace}]}
        basis = _component_basis(shaped, window, intent, [year+'N0001'], window.get('annualScenario', 'BUDGET'))
        if basis:
            groups.append(basis)
    if len(groups) != 1:
        return
    basis = groups[0]
    dim, children = basis['axis'], basis['children']
    if any(row.get('valueState') != 'PRESENT' for row in children):
        raise AnalysisError('ALLOCATION_ANNUAL_QUOTA_EMPTY','年度预算已经查询，其中有分项缺少年度额度。')
    names = annual_member_names(children, dim)
    ready = await actual_inputs(service, children, names, window, dim, 'ACTUAL')
    if ready:
        spec = {**suggested_method(window), 'annualPeriod':year+'N0001','annualScenario':window.get('annualScenario', 'BUDGET'),
                'memberDimension':dim,'members':list(names),**legacy_scene_spec(window),
                'places':allocation_places(children,window,requested_allocation_places(state.get('request','')))}
        known[key] = {**ready, 'monthlyPlan':spec}
        return known[key]


async def offer_annual_inputs(service, artifact, window):
    """Offer fresh annual quotas and dated history selected from the same application coordinates."""
    from . import source_views
    from .allocation_evidence import allocation_places
    turn = service.turn
    if (not turn or not window or not service.allocation_reader or not (window.get('plans') or window.get('requiredMethod') == 'HISTORY_SHARE')
            or turn.state.get('adoptedReportRef') or turn.state.get('allocationBaselines')
            or any(turn.state.get('executionPolicy', {}).get(k) is False for k in ('sourceQueries','computations'))
            or any(v.get('allocationEvidence') for v in artifact.get('derivedValues', ()))):
        return
    basis = historical_component_basis(artifact, window, allocation_query_intent(turn.state))
    if not basis:
        return await current_quota_inputs(service, artifact, window)
    axis, children, names = basis['axis'], basis['children'], basis['names']
    history = current_actuals(basis['observations'].values(), children, axis, window['periods'], reference_scene(window), window.get('historyDimensions'))
    historical = source_selections(history, axis)
    if not historical:
        return
    period = window['quotaYear'] + 'N0001'
    key = digest([basis['context'], axis, basis['query'], historical])
    cache = turn.state.setdefault('allocationRevisionSources', {})
    if key in cache:
        return cache[key]
    expected = snapshot(service)
    origin = service.store.get_capture(service.owner, historical[0]['captureRef'])
    capture = await service.allocation_reader(turn, origin, basis['context'], basis['query'])
    require_unchanged(service, expected)
    catalog = [r for r in service.sources.catalog(capture, axis)
               if all((r.get('context') or {}).get(k) == v for k,v in basis['context'].items())]
    quotas = current_actuals(catalog, children, axis, [period], window.get('annualScenario', 'BUDGET'))
    if any(r.get('valueState') != 'PRESENT' for r in quotas):
        raise AnalysisError('ALLOCATION_ANNUAL_QUOTA_EMPTY', '预算服务已查完目标年度，其中有分项的年度额度为空。',
                            {'period':period, 'emptyMembers':[names[r['dimensions'][axis]] for r in quotas
                                                              if r.get('valueState') != 'PRESENT']})
    annual = source_selections(quotas, axis)
    if not annual:
        return
    choices = []
    for selections, role in ((annual,'PRIMARY'), (historical,'REFERENCE')):
        choices.extend({'sourceRef':view['sourceRef'],'role':role} for view in source_views.register_selections(turn,selections))
    spec = {**suggested_method(window),'annualPeriod':period,'annualScenario':window.get('annualScenario', 'BUDGET'),**legacy_scene_spec(window),
            'memberDimension':axis,'members':list(names),
            'places':allocation_places(quotas, window, requested_allocation_places(turn.state.get('request','')))}
    cache[key] = {'subjectSources':choices,'originAnalysisRef':artifact.get('analysisRef'),
                  'annualCount':len(quotas),'actualCount':len(history),
                  'historyPeriod':window['quote'],'periodScenarios':window.get('periodScenarios',{}),'captureRef':capture['captureRef'],'monthlyPlan':spec}
    return cache[key]


async def actual_inputs(service, quotas, names, window, dim, scene):
    """Recover the distinct historical operand only from these verified annual coordinates."""
    from . import source_views
    turn = service.turn
    if not turn or window.get('historyDimensions'):
        return
    if turn.state.get('executionPolicy', {}).get('computations') is False or turn.state.get('adoptedReportRef'):
        return
    quota_inputs = source_selections(quotas, dim)
    if not window['periods']:
        if not quota_inputs:
            return
        choices = [{'sourceRef': v['sourceRef'], 'role': 'PRIMARY'} for v in source_views.register_selections(turn, quota_inputs)]
        return {'subjectSources': choices, 'annualCount': len(quotas), 'actualCount': 0,
                'historyPeriod': window['quote'], 'periodScenarios': window.get('periodScenarios', {}), 'captureRef': quota_inputs[0]['captureRef']}
    scenes = reference_scene(window, scene)
    draft = history_request(quotas, [names[r['dimensions'][dim]] for r in quotas], {**window, 'periodScenarios': scenes}, turn.state.get('queryIntent'))
    if not draft or not quota_inputs:
        return
    expected = snapshot(service)
    key = digest([quota_inputs, dim, window['periods'], scenes])
    cache = turn.state.setdefault('allocationRevisionSources', {})
    if key not in cache:
        origin = service.store.get_capture(service.owner, quota_inputs[0]['captureRef'])
        context, _ = draft
        refs = list(turn.state.get('queryCaptureRefs', ()))
        from .allocation_evidence import previous_allocation_window
        previous = previous_allocation_window(turn.state)
        if previous and previous['periods'] == window['periods']:
            refs.extend(turn.state['businessContexts'][-1].get('captureRefs', ()))
        rows = []
        for ref in dict.fromkeys(refs):
            try:
                capture = service.store.get_capture(service.owner, ref)
            except AnalysisError as error:
                if error.code == 'NOT_FOUND':
                    continue
                raise
            if (capture.get('originalToolName') != 'execute_budget_query'
                    or any(capture.get(key) != origin.get(key) for key in ('resourceId', 'connectionFingerprint'))
                    or str(capture.get('captureState', '')).upper() not in ('SUCCESS', 'SUCCEEDED')):
                continue
            adapter = service.sources.for_capture(capture)
            receipt = adapter.raw_receipt(capture['response'])
            if receipt.get('status') in ('SUCCEEDED', 'PARTIAL') and all(
                    (receipt.get('context') or {}).get(k) == v for k, v in context.items()):
                rows.extend(r for r in service.sources.catalog(capture, dim)
                            if all((r.get('context') or {}).get(k) == v for k, v in context.items()))
        matched = _matched_periods(rows, quotas, dim, window['periods'], scenes, window.get('historyDimensions'))
        # Fetch contiguous gaps for exactly the affected members. An empty source cell counts as read.
        from itertools import groupby
        wanted = {r['dimensions'][dim]: r for r in quotas}
        def gap_key(item):
            index, period = item
            # Consecutive calendar months have the same month index minus sequence index.
            calendar = int(period[:4])*12 + int(period[5:])
            return tuple(m for m in wanted if (m, period) not in matched), calendar-index, period[:4], scene_at(scenes, period)
        for (missing, _, _, _), group in groupby(enumerate(window['periods']), key=gap_key):
            periods = [period for _, period in group]
            if not missing:
                continue
            if not service.allocation_reader or turn.state.get('executionPolicy', {}).get('sourceQueries') is False:
                return
            gap = {**window, 'periods': periods, 'periodScenarios': scenes}
            if periods != window['periods']:
                labels = [f'{p[:4]}年{int(p[5:])}月' for p in (periods[0], periods[-1])]
                gap['quote'] = '至'.join(dict.fromkeys(labels))
            requested = history_request([wanted[m] for m in missing], [names[m] for m in missing],
                                        gap, turn.state.get('queryIntent'))
            captured = await service.allocation_reader(turn, origin, *requested)
            require_unchanged(service, expected)
            rows.extend(r for r in service.sources.catalog(captured, dim)
                        if all((r.get('context') or {}).get(k) == v for k, v in context.items()))
        actuals = current_actuals(rows, quotas, dim, window['periods'], scenes, window.get('historyDimensions'))
        actual_inputs = source_selections(actuals, dim)
        if not actual_inputs:
            return
        choices = []
        for inputs, role in ((quota_inputs, 'PRIMARY'), (actual_inputs, 'REFERENCE')):
            choices.extend({'sourceRef': v['sourceRef'], 'role': role}
                           for v in source_views.register_selections(turn, inputs))
        cache[key] = {'subjectSources': choices, 'annualCount': len(quotas), 'actualCount': len(actuals),
                      'historyPeriod': window['quote'], 'periodScenarios': window.get('periodScenarios', {}), 'captureRef': actual_inputs[0]['captureRef']}
    return cache[key]


async def prepare_revision(service, plan, window, *, offer_only=False):
    from .allocation_evidence import stored_quota_scopes
    if window.get('compareQuotaChanges') or (service.turn.state.get('allocationHistory') or {}).get('compareQuotaChanges'):
        return
    guided = plan['guidedPlan']
    baseline = guided['baseline']
    artifact = service.store.get_analysis(service.owner, baseline['analysisRef'])
    product = next(row for row in artifact['derivedValues'] if row['derivedId'] == baseline['outputRef'])
    run = next(r for r in artifact['pythonRuns'] if r['runRef'] == product['pythonRunRef'])
    refs = set(run['allocation']['annualRefs'])
    quotas = [r for r in run['inputRecords'] if r['ref'] in refs]
    dim = guided['memberDimension']
    if {r['dimensions'][dim]: annual_scope(r) for r in quotas} != stored_quota_scopes(product['allocationEvidence'], artifact):
        return
    # A frozen quota or baseline stays immutable while the current dated actuals are read separately.
    prior_caps = set(artifact.get('captureRefs', []))
    if not offer_only:
        for item in service.turn.state.get('historyReferences', []):
            if item.get('use') == 'FACTS':
                view = service.store.get_source_view(service.owner, item['sourceRef'])
                if view['selection']['captureRef'] not in prior_caps:
                    return
    return await actual_inputs(service, quotas, plan['members'], window, dim, guided.get('historyScenario', 'ACTUAL'))


async def revision_quota_inputs(service, spec, window):
    """Offer the selected historical plan's individual quotas and current actuals without replacing adopted facts."""
    from .allocation_evidence import history_plan_reference
    if not service.turn or spec.get('method') != 'GUIDED' or window.get('compareQuotaChanges'):
        return
    state = service.turn.state
    references = state.get('allocationBaselines') or []
    if len(references) != 1 or state.get('scopeEdits') or state.get('adoptedReportRef'):
        return
    baseline = references[0]
    if spec.get('baseline', baseline) != baseline:
        return
    requested = state.get('allocationHistory') or requested_allocation_history(state.get('request', ''))
    if requested is None:
        declared = state.get('allocationHistory') or {}
        if declared.get('quote') and declared['quote'] in state.get('request', ''):
            requested = declared
    if not requested or not same_reference_window(requested, window):
        return
    prior = service.store.get_analysis(service.owner, baseline['analysisRef'])
    product = next((row for row in prior.get('derivedValues', []) if row.get('derivedId') == baseline['outputRef']
                    and row.get('allocationEvidence')), None)
    if not product or not product['allocationEvidence'].get('annualScopes') or prior.get('publicationState') != 'PUBLISHED':
        return
    plan = history_plan_reference(baseline['analysisRef'], product, prior)
    guided = plan.get('guidedPlan')
    if (not guided or set(spec.get('members', [])) != set(guided['members']) or any(
            spec.get(key, guided.get(key)) != guided.get(key) for key in
            ('annualPeriod', 'annualScenario', 'memberDimension')) or (
            'referencePeriods' not in window and spec.get('historyScenario', guided.get('historyScenario')) != guided.get('historyScenario'))):
        return
    return await prepare_revision(service, plan, window, offer_only=True)


async def recover_history(service, spec, window, inputs):
    from .allocation_evidence import annual_member_names
    from .monthly_plan import selected_quotas
    turn = service.turn
    if not turn:
        return
    # AnalysisTask already bound the question's history operand or its confirmed
    # follow-up reference. Older conversations may have only the original text.
    requested = turn.state.get('allocationHistory') or requested_allocation_history(turn.state.get('request', ''))
    if not requested or not same_reference_window(requested, window):
        return
    _, by_member = selected_quotas(spec, inputs)
    quotas = list(by_member.values())
    dim = spec['memberDimension']
    return await actual_inputs(service, quotas, annual_member_names(quotas, dim), window, dim, spec.get('historyScenario', 'ACTUAL'))


async def calculate_observed_plan(service, ready, spec):
    """Freeze the exact selected quota and month cells. Keep any existing user selections intact."""
    views = [service.store.get_source_view(service.owner, r['sourceRef'])['selection'] for r in ready['subjectSources']]
    selections = [{**view, 'role': r['role']} for view, r in zip(views, ready['subjectSources'])]
    state = service.turn.state
    from .prepared_inputs import task_basis
    key = digest([task_basis(service), selections, spec])
    scope = {'label': state.get('goal') or state['request'], 'selectionReason': '年度额度及相同业务坐标的历史月份',
             'contextMode': 'COMPOSITE', 'memberDimension': spec['memberDimension']}
    # build() verifies all previously adopted inputs before accepting the separately verified operands.
    kwargs = {} if state.get('adoptedInputs') else {'scope': scope}
    built = await service.build(operations=[], requestKey='monthly-operands-' + key,
                                _component_selections=selections, **kwargs)
    from .python_analysis import analyze
    return await analyze(service, inputSetRef=built['inputSetRef'], monthlyPlan=spec,
                         purpose='依据选定分项各自的历史月值编制月表', requestKey='monthly-observed-' + key,
                         answerOutputs=['monthly_plan'], _recover_missing_history=False)


async def correct_history_report(service, artifact, window, options):
    if window.get('requiredMethod') != 'HISTORY_SHARE' or len(options) != 1:
        return None
    option = options[0]
    metric = (service.turn.state.get('queryIntent') or {}).get('metric')
    if not window.get('requestedMembers') and (not metric or metric != option['sourceParent']):
        return None
    spec = option['calculation']['monthlyPlan']
    from .python_analysis import input_record, input_with_receipt
    inputs = [input_with_receipt(input_record(row['factId'], row), row) for row in artifact['facts']]
    ready = await recover_history(service, spec, window, inputs)
    if ready:
        fixed = await calculate_observed_plan(service, ready, spec)
        from .allocation_evidence import verified_plan
        ref = fixed['analysisRef']
        if verified_plan(service.store.get_analysis(service.owner, ref), window):
            refs = service.turn.state.setdefault('buildRefs', [])
            if ref not in refs:
                refs.append(ref)
            return {'analysisRef': ref, 'pythonRunRef': fixed['pythonRunRef'], 'actualCount': ready['actualCount']}


async def rebuild_comparison(service, artifact, window):
    from .allocation_evidence import history_plan_reference, previous_allocation_window, verified_plan
    prior_window = window.get('comparisonHistoryWindow') or previous_allocation_window(service.turn.state)
    if not prior_window or prior_window['quote'] != window['comparisonHistoryPeriod']:
        return None
    for table in artifact.get('derivedValues', ()):
        proof = table.get('allocationEvidence') or {}
        if proof.get('method') != 'GUIDED' or not verified_plan({**artifact, 'derivedValues': [table]}, window | {'comparisonHistoryPeriod': None}):
            continue
        plan = history_plan_reference(artifact['analysisRef'], table, artifact)
        if not plan.get('guidedPlan'):
            continue
        spec = plan_for_reference({**plan['guidedPlan'], 'method': 'HISTORY_SHARE', 'referenceBasis': 'PREVIOUS'}, prior_window['quote'],
                                  structured='referencePeriods' in prior_window)
        spec.pop('baseline')
        run = next(r for r in artifact['pythonRuns'] if r['runRef'] == table['pythonRunRef'])
        annual = set(run['allocation']['annualRefs'])
        quotas = [r for r in run['inputRecords'] if r['ref'] in annual]
        ready = await actual_inputs(service, quotas, plan['members'], prior_window, spec['memberDimension'], spec.get('historyScenario', 'ACTUAL'))
        if ready:
            rebuilt = await calculate_observed_plan(service, ready, spec)
            refs = service.turn.state.setdefault('buildRefs', [])
            if rebuilt['analysisRef'] not in refs:
                refs.append(rebuilt['analysisRef'])
            return rebuilt['analysisRef']
    return None


async def freeze_selected_operands(service, result):
    """An explicit choice of the offered source pair can now be used by the ordinary calculation tool."""
    from .prepared_inputs import freeze_input_set, task_basis
    state = service.turn.state
    chosen = {(r['sourceRef'],r['role']) for r in state.get('adoptedInputs', [])}
    for ready in state.get('allocationRevisionSources', {}).values():
        if chosen != {(r['sourceRef'],r['role']) for r in ready['subjectSources']}:
            continue
        key = digest([task_basis(service), ready])
        previous = state.get('frozenAllocationOperands', {})
        if previous.get('key') == key:
            result['allocationInputs'] = {**ready, **previous['refs']}
            return
        built = await service.build(operations=[], requestKey='allocation-inputs-' + key)
        artifact = service.store.get_analysis(service.owner, built['analysisRef'])
        saved = freeze_input_set(service, artifact, examples=0)
        refs = {'analysisRef':built['analysisRef'], 'inputSetRef':saved['inputSetRef']}
        state['frozenAllocationOperands'] = {'key':key,'refs':refs}
        result['allocationInputs'] = {**ready, **refs}
        return


def quota_revision_context(service, references, declaration):
    """An explicit reference to a published plan's quotas can select that plan as a whole."""
    from .allocation_evidence import continues_allocation, history_plan_choices
    if (not isinstance(references, list) or len(references) != 1 or not isinstance(references[0], dict)
            or declaration.get('mode') not in ('ANALYSIS','REPORT')
            or any(declaration.get(k) for k in ('scopeEdits','subjectSources','analysisRef','comparison','investigations'))):
        return
    ref = references[0]
    context = declaration.get('context') or {}
    state = service.turn.state
    question = state.get('request', '')
    mention = ''.join(str(ref.get('mention') or '').split())
    if (ref.get('use') != 'FACTS' or ref.get('role','PRIMARY') != 'PRIMARY' or ref.get('sourceRef')
            or context.get('mode') not in (None,'CONTINUE') or not ref.get('contextRef')
            or context.get('contextRefs') not in (None, [], [ref['contextRef']])
            or not re.search(r'年度(?:预算|额度|目标)|全年(?:预算|额度|目标)', mention)
            or mention not in ''.join(question.split()) or not continues_allocation(question)):
        return
    source = next((r for r in state.get('businessContexts', ()) if r['contextRef'] == ref['contextRef']
                   and r.get('kind') == 'DELIVERED' and r.get('status') == 'READY'), None)
    if not source:
        return
    plans = history_plan_choices(service, question, selected_contexts=[ref['contextRef']], selected_scope=True)
    if len(plans) == 1 and plans[0][0] == source.get('analysisRef'):
        return {**context, 'mode':'CONTINUE', 'contextRefs':[source['contextRef']]}


async def offer_revision(service, result, *, explicit):
    from . import source_views
    from .allocation_evidence import continues_allocation
    state = service.turn.state
    plans = result.get('allocationBasis', {}).get('deliveredHistoricalPlans', [])
    window = state.get('allocationHistory') or requested_allocation_history(state.get('request', ''))
    if (not service.allocation_reader or len(plans) != 1 or not plans[0].get('guidedPlan') or not window
            or not continues_allocation(state['request']) or plans[0]['baseline'] not in state.get('allocationBaselines', [])
            or state.get('scopeEdits') or state.get('adoptedReportRef')
            or state.get('executionPolicy', {}).get('sourceQueries') is False or state.get('executionPolicy', {}).get('computations') is False):
        return
    plan = plans[0]
    previous = plan.get('historyWindow')
    if (same_reference_window(previous, window) if previous is not None else window['quote'] == plan['historyPeriod']):
        return
    plan['guidedPlan'] = plan_for_reference(plan['guidedPlan'], window['quote'], structured='referencePeriods' in window)
    try:
        ready = await prepare_revision(service, plan, window)
        if not ready:
            return
        result['allocationInputs'] = dict(ready)
        selected = source_views.select(service.turn, ready['subjectSources'])
        adopted = state.get('adoptedInputs', [])
        if source_views.input_identity(selected) != source_views.input_identity(adopted):
            prior = service.store.get_analysis(service.owner, plan['baseline']['analysisRef'])
            prior_refs = {s['captureRef'] for s in prior.get('plan', {}).get('selections', [])}
            if explicit or any(x['selection']['captureRef'] not in prior_refs for x in adopted) or state.get('objectives'):
                return
            source_views.install(service.turn, selected)
            service.store.pin_source_views(service.owner, [i['sourceRef'] for i in selected])
            result.update(subjectSources=ready['subjectSources'], inputSetVersion=state.get('inputSetVersion'))
        await freeze_selected_operands(service, result)
    except AnalysisError as error:
        if error.code in ('TASK_INPUTS_CHANGED', 'TASK_TURN_CHANGED', 'PREPARATION_TURN_CHANGED'):
            raise
        result['allocationSourceIssue'] = error.as_dict()

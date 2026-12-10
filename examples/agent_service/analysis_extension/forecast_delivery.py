"""Use the application's period rule and same-scope reads for closing forecasts."""
import re
from decimal import Decimal

from .budget_allocation import allocate_periods, base_unit, remaining_forecast
from .models import AnalysisError


def observations(receipt):
    data = receipt.get('data') or {}
    if receipt.get('status') != 'SUCCEEDED' or data.get('complete') is not True or data.get('unresolvedGroups'):
        return []
    rows = []
    for result in data.get('resultSets', ()):
        context = result.get('context') or {}
        for row in result.get('rows', ()):
            rows.append({**row, 'ref': row['factId'], 'bindingRef': (context.get('target') or {}).get('formBindingKey'),
                         'formName': context.get('formName'), 'taskName': context.get('taskName'),
                         'context': context.get('baseContext') or {}})
    return rows


def _key(row):
    return (row.get('bindingRef'), row.get('measureCode'), row.get('context', {}).get('sourceId'),
            row.get('context', {}).get('snapshotId'), tuple(sorted((row.get('dimensions') or {}).items())))


def closing_request(question, *, calculation_quote=None):
    """An explicit request to calculate a forecast for the outstanding calendar period."""
    action = r'(?:算出|测算|推算|倒算|估算|计算)\s*(?:出\s*)?'
    pattern = (rf'(?P<action>{action})?' + r'(?:(?:(?:剩余|余下|剩下)\s*)?(?:第\s*)?(?P<quarter>[一二三四1-4])\s*季度|'
               r'(?P<start>1[0-2]|0?[1-9])\s*(?:月?\s*[-—–至到~～]\s*(?P<end>1[0-2]|0?[1-9])\s*)?月份?|'
               r'(?:剩余|余下|剩下)(?:期间|月份)?)'
               r'\s*(?:的\s*)?预计(?:数|值|额|金额|合计)?')
    spans = [m.span() for m in re.finditer(re.escape(calculation_quote), question)] if calculation_quote else []
    for match in re.finditer(pattern, question):
        if not match['action'] and not any(start <= match.start() and match.end() <= end for start, end in spans):
            continue
        if not re.search(r'(?:不用|无需|不要|不必|不需要)\s*(?:再|另行)?\s*$', question[:match.start()]):
            return match
    return None


def _closing_months(question, outstanding, *, calculation_quote=None):
    match = closing_request(question, calculation_quote=calculation_quote)
    if not match:
        return None
    if match['quarter']:
        q = match['quarter'].translate(str.maketrans('一二三四','1234'))
        return set(range(int(q)*3-2, int(q)*3+1))
    if match['start']:
        return set(range(int(match['start']),int(match['end'] or match['start'])+1))
    return outstanding


def closing_value_plan(question, intent, objectives):
    """Bind two declared value goals to the annual forecast and closed monthly actuals."""
    from .budget_period_selection import annual_caption_year

    if not isinstance(question, str) or not isinstance(intent, dict) or not isinstance(objectives, list) or len(objectives) not in (2, 3):
        return None
    metric = intent.get('metric')
    common = [intent[k] for k in ('form', 'population', 'task') if intent.get(k)]
    if (not all(isinstance(word, str) and word and word in question for word in [metric, *common])
            or any(not isinstance(goal, dict) or goal.get('capability') != 'VALUES'
                   or not isinstance(goal.get('question'), str)
                   or (goal.get('subjectText') != metric if goal.get('subjectText') else metric not in goal['question'])
                   or goal.get('role', 'PRIMARY') != 'PRIMARY' or goal.get('membersFromObjective')
                   or goal.get('dataPeriod') for goal in objectives)):
        return None
    scope_text = question
    for name in [metric, *common]:
        scope_text = scope_text.replace(name, '')
    if '预算' in scope_text:
        # A separately requested budget is a third operand, even if the declare omitted it.
        return None
    closing = closing_request(question)
    if not closing:
        return None
    year_pattern = r'(?<![\d.])(?:(?:19|20)[0-9]{2}|[0-9]{2})\s*年'
    years = {annual_caption_year(hit.group()): hit.group() for hit in re.finditer(year_pattern, question)}
    if len(years) != 1 or None in years:
        return None
    year, annual_text = next(iter(years.items()))
    annual = r'全年\s*(?:的\s*)?预计'
    interval = r'(?<![\d.])0?1\s*月?\s*[-—–至到~～]\s*(1[0-2]|0?[1-9])\s*月份?'
    monthly_actual = r'\s*(?:的\s*)?(?:(?:逐月|各月|每月|分月|按月)\s*(?:的\s*)?)?实际(?![数值]?\s*(?:累计|累計))'
    quotes = list(re.finditer(interval + monthly_actual, question))
    if not re.search(annual, question) or len(quotes) != 1:
        return None
    actual_text = re.match(interval, quotes[0].group()).group()
    end = int(quotes[0][1])
    outstanding = set(range(end + 1, 13))
    if not outstanding or _closing_months(question, outstanding) != outstanding:
        return None
    forecasts = [g['question'] for g in objectives if re.search(annual, g['question'])]
    actuals = [g['question'] for g in objectives if (match := re.search(interval + monthly_actual, g['question']))
               and int(match[1]) == end]
    if len(forecasts) != 1 or len(actuals) != 1 or forecasts == actuals:
        return None
    extra = [goal['question'] for goal in objectives if goal['question'] not in (forecasts[0], actuals[0])]
    if len(extra) != len(objectives) - 2:
        return None
    if extra:
        # The application may also be asked whether the remaining months already have filed forecasts.
        remaining_quote = closing.group().removeprefix(closing['action'] or '').split('预计')[0].strip()
        if '预计' not in extra[0] or re.sub(r'\s+', '', remaining_quote) not in re.sub(r'\s+', '', extra[0]):
            return None
    for goal in objectives:
        declared_years = {annual_caption_year(hit.group()) for hit in re.finditer(year_pattern, goal['question'])}
        if declared_years - {year}:
            return None
    first = {'type': 'MONTH', 'year': year, 'period': 1}
    items = [
        {'terms': [metric], 'scenario': '预计', 'periodText': annual_text,
         'periodRequest': {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': year}}},
        {'terms': [metric], 'scenario': '实际', 'periodText': actual_text,
         'periodRequest': {'kind': 'RANGE', 'start': first, 'end': {**first, 'period': end}}},
    ]
    if extra:
        start = {**first, 'period': end + 1}
        period = ({'kind':'PERIOD', 'start':start} if end == 11 else
                  {'kind':'RANGE', 'start':start, 'end':{**first, 'period':12}})
        items.append({'terms':[metric], 'scenario':'预计', 'periodText':remaining_quote, 'periodRequest':period})
    return {'items': items, 'shared': common, 'calculationQuote': closing.group()}, [forecasts[0], actuals[0], *extra]


def closing_source_facts(state, facts, contexts):
    """Keep only the requested calendar/scenario cells when a closing analysis stops early."""
    from .business_tables import source_data_period

    explicit_plan = state.get('comparisonPlan')
    if explicit_plan and not explicit_plan.get('objectiveBindings'):
        return facts
    pair = closing_value_plan(state.get('request', ''), state.get('queryIntent'), state.get('objectives'))
    if not pair:
        return facts
    actual = pair[0]['items'][1]
    end = actual['periodRequest']['end']
    year, cutoff = end['year'], end['period']
    months = [f'{year}Y{month:04}' for month in range(1, 13)]
    periods = {'ACTUAL': set(months[:cutoff]), 'FORECAST': {f'{year}N0001', *months[cutoff:]}}
    by_ref = {ref: context for group in contexts for ref, context in group.items()}
    selected = []
    for fact in facts:
        context = by_ref.get(fact.get('contextRef', fact.get('sourceContextId')), {})
        dims = {**(context.get('effectiveDimensions') or {}), **(fact.get('effectiveDimensions') or {}),
                **(fact.get('dimensions') or {})}
        if source_data_period(fact) in periods.get(dims.get('MD_SCENE'), ()):
            selected.append(fact)
    return selected


def _source_metric(row, caption):
    """A saved display name can qualify the native member with its form name."""
    from .scope_changes import qualified_member_caption
    from .condition_context import SYSTEM_DIMENSIONS
    if not caption:
        return None
    coordinates = row.get('dimensions') or {}
    names = row.get('dimensionNames') or {}
    members = set()
    for proof in row.get('conditionEvidence', ()):
        axis = proof.get('dimensionCode') or proof.get('baseDataCode')
        if (axis and axis not in SYSTEM_DIMENSIONS and coordinates.get(axis)
                and proof.get('objectCode') == coordinates[axis]
                and qualified_member_caption(caption, row.get('formName'), names.get(axis))):
            members.add(names[axis])
    return members.pop() if len(members) == 1 else caption


def _calendar_months(period):
    """Inclusive first and last month of a declared interval in one calendar year."""
    from .budget_period_selection import bounds, type_code

    def edge(point, *, last):
        year, number = point.get('year'), point.get('period', 1)
        if (type(year) is not int or not 1000 <= year <= 9999 or type(number) is not int or
                ('period' not in point and point.get('type') != 'YEAR')):
            return None
        unit = type_code(point.get('type'))
        if unit == 'H' and number in (1, 2):
            return year, (number - 1) * 6 + (6 if last else 1)
        span = bounds(f'{year}{unit}{number:04}')
        if span:
            return year, (span[1] if last else span[0] + 1) - year * 12

    kind = period.get('kind')
    start, end = period.get('start') or {}, period.get('end') or {}
    if kind not in ('PERIOD', 'RANGE', 'YEAR_TO_DATE') or (kind == 'PERIOD' and end and end != start):
        return None
    finish = edge(start if kind == 'PERIOD' else end, last=True)
    if not finish:
        return None
    begin = (finish[0], 1) if kind == 'YEAR_TO_DATE' else edge(start, last=False)
    if begin and begin[0] == finish[0] and begin[1] <= finish[1]:
        return begin[0], begin[1], finish[1]


def declared_closing_calendar(plan, question):
    if (plan.get('calculation') != 'REMAINING_FORECAST' or
            not plan.get('calculationQuote') or plan['calculationQuote'] not in question):
        return None
    from .scope_changes import scenario_name
    annual, closed, residuals = [], [], []
    items = plan.get('items', [])
    if not items or len({tuple(i.get('terms', ())) for i in items}) != 1:
        return None
    for item in items:
        p = item.get('periodRequest') or {}
        start = p.get('start') or {}
        scene = scenario_name(item.get('scenario') or '')
        if scene == '预计' and p.get('kind') == 'PERIOD' and start.get('type') == 'YEAR':
            annual.append(start.get('year'))
        elif scene == '实际':
            span = _calendar_months(p)
            if not span or span[1] != 1:
                return None
            closed.append((span[0], span[2]))
        elif scene == '预计':
            residuals.append(p)
        else:
            return None
    if len(annual) != 1 or len(closed) != 1:
        return None
    year, cutoff = closed[0]
    if type(year) is not int or year != annual[0] or type(cutoff) is not int or not 1 <= cutoff < 12:
        return None
    if any(_calendar_months(p) != (year, cutoff + 1, 12) for p in residuals):
        return None
    return year, cutoff


def closing_calendar(state):
    """Identify the independent annual and monthly operands for an explicit closing calculation."""
    from .budget_period_selection import annual_caption_year
    from .query_comparison import explicit_scene
    question = state.get('request', '')
    declared = state.get('comparisonPlan') or {}
    quote = declared.get('calculationQuote')
    if (state.get('executionPolicy', {}).get('computations') is False
            or explicit_scene(question, '实际累计') or _filed_only(question)):
        return None
    if declared.get('calculation'):
        return declared_closing_calendar(declared, question)
    if not re.search(r'全年\s*(?:的\s*)?预计', question):
        return None
    if not closing_request(question, calculation_quote=quote):
        # A request for the outstanding total can express the operation without a verb.
        remainder = re.search(r'(?:剩余|余下|剩下)(?:第?[一二三四1-4]季度|(?:期间|月份)?)的?预计(?:数|金额)?(?:合计|总额)', question)
        if not remainder:
            return None
        quote = remainder.group()
    years = {annual_caption_year(m.group()) for m in re.finditer(r'(?<!\d)(?:\d{4}|\d{2})\s*年', question)}
    ends = {int(v) for v in re.findall(r'(?<!\d)0?1\s*月?\s*[-—–至到~～]\s*(\d{1,2})\s*月\s*(?:的\s*)?(?:(?:逐月|每月|各月|分月)\s*)?实际', question)}
    if len(years) == len(ends) == 1:
        year, end = years.pop(), ends.pop()
        remaining = set(range(end + 1, 13))
        if 0 < end < 12 and _closing_months(question, remaining, calculation_quote=quote) == remaining:
            return year, end


def verify_closing_sources(state, artifact):
    """Require actual service evidence for each source grain before publishing a closing report."""
    from .business_tables import source_data_period
    calendar = closing_calendar(state)
    projection = state.get('closingForecast') or {}
    if not calendar:
        context = _followup_context(state, locating=True)
        if context and context[0].get('kind') == 'PENDING':
            calendar = closing_calendar(context[0])
            projection = state.get('forecastFollowup') or {}
    if not calendar or artifact.get('partialReason'):
        return
    year, end = calendar
    contexts = {c.get('sourceContextId'):c for c in artifact.get('sourceContexts', ())}
    annual = f'{year}N0001'
    months = {f'{year}Y{m:04}' for m in range(1, end+1)}
    coordinates = {}
    for row in artifact.get('facts', ()):
        if row.get('valueState') not in ('PRESENT','NULL','NO_DATA','NO_VALUE'):
            continue
        context = contexts.get(row.get('sourceContextId'), {})
        dims = {**(context.get('effectiveDimensions') or {}), **(row.get('effectiveDimensions') or {}), **(row.get('dimensions') or {})}
        period = source_data_period(row)
        scene = dims.pop('MD_SCENE', None)
        dims.pop('DATATIME', None)
        key = (row.get('bindingRef'), row.get('sourceMeasureCode') or row.get('measureCode'), tuple(sorted(dims.items())))
        coordinates.setdefault(key, set()).add((scene, period))
    if projection.get('asOf') == f'{year}Y{end:04}' and projection.get('proofRef') and projection.get('sourceRefs'):
        return
    recovered = state.get('closingAnnualRead') or {}
    for (binding, measure, dimensions), cells in coordinates.items():
        if ('FORECAST', annual) in cells and all(('ACTUAL', month) in cells for month in months):
            return
        if (recovered.get('asOf') == f'{year}Y{end:04}' and recovered.get('captureRef')
                and recovered.get('bindingRef') == binding and recovered.get('measureCode') == measure
                and recovered.get('dimensions') == dict(dimensions) and recovered.get('valueState') in ('NULL','NO_DATA','NO_VALUE')
                and all(('ACTUAL', month) in cells for month in months)):
            return
    raise AnalysisError('CLOSING_FORECAST_SOURCES_REQUIRED',
        f'请分别取同一业务坐标的 {year} 年度预计数和 1—{end} 月逐月实际数。月度预计空值只能说明这些月份未填。'
        '年度预计成功返回空值时，可直接说明全年为空、无法用差额计算。',
        {'requiredAnnualPeriod':annual, 'annualScenario':'FORECAST', 'actualPeriods':sorted(months),
         'actualScenario':'ACTUAL', 'requiresSourceQuery':True})


async def _read_forecast(turn, target, ref, metric, period, caption, purpose, *, scene='预计数'):
    from .allocation_material import _member_request
    from .adapters.budget_v2 import receipt_from_capture
    if (not metric or not turn.service.allocation_reader
            or turn.state.get('executionPolicy', {}).get('sourceQueries') is False):
        return None, []
    query = _member_request([target], [metric], caption, period, scene, intent=turn.state.get('queryIntent'))
    if not query:
        return None, []
    snapshot, arguments = query
    try:
        origin = turn.service.store.get_capture(turn.service.owner, ref)
        proof = await turn.service.allocation_reader(turn, origin, snapshot, {**arguments, 'purpose':purpose})
        return proof['captureRef'], observations(receipt_from_capture(proof))
    except AnalysisError as error:
        if error.code in ('TASK_TURN_CHANGED','PREPARATION_TURN_CHANGED'):
            raise
        return None, []


def _filed_only(question):
    return bool(re.search(r'(?:仅|只)(?:查|取|列|看)(?:原表|表内|表中|表里)|'
                          r'(?:不用|不要|无需|不需|不需要|不必)\s*(?:再|另行)?\s*(?:推算|计算|估算|测算|倒算)', question))


async def prepare(turn, plan):
    from .query_comparison import matching_sources
    state = turn.state
    question = state.get('request', '')
    if (state.get('mode') not in ('DIRECT', 'ANALYSIS', 'REPORT')
            or state.get('mode') != 'DIRECT' and not plan.get('calculationQuote')
            or state.get('executionPolicy', {}).get('computations') is False
            or _filed_only(question)):
        return
    sources = matching_sources(turn, plan)
    if len(sources) != len(plan['items']):
        return
    terms = {tuple(i.get('terms', ())) for i in plan['items']}
    common = next(iter(terms)) if len(terms) == 1 else ()
    return await _projection(turn, [(s.capture_ref, observations(s.selected_receipt)) for s in sources.values()],
                             metric=common[0] if len(common) == 1 else None)


async def recover_closing_inputs(turn, artifact, *, prior_context=None):
    """Complete the annual and monthly operands using the uniquely identified business cell."""
    from .adapters.budget_v2 import receipt_from_capture
    from .condition_context import SYSTEM_DIMENSIONS
    state = turn.state
    basis = ({**prior_context, 'executionPolicy': state.get('executionPolicy', {})} if prior_context else state)
    scope = prior_context.get('intent', {}) if prior_context else state.get('queryIntent') or {}
    calendar = closing_calendar(basis)
    metric = scope.get('metric')
    if not calendar or not metric:
        return
    if not prior_context and state.get('closingForecast'):
        return state['closingForecast']
    year, end = calendar
    monthly = {f'{year}Y{i:04}' for i in range(1, end+1)}
    remaining = {f'{year}Y{i:04}' for i in range(end+1, 13)}
    annual = f'{year}N0001'
    selected = set(artifact.get('captureRefs', ()))
    selected.update(ref for f in artifact.get('facts', ()) for ref in f.get('captureRefs', ()))
    rows = {}
    anchors = {}
    def coordinate(r):
        return (*_key(r)[:4], tuple(sorted((k, v) for k, v in r['dimensions'].items() if k not in ('DATATIME','MD_SCENE'))))
    for ref in sorted(selected):
        try:
            cap = turn.service.store.get_capture(turn.service.owner, ref)
        except AnalysisError as error:
            if error.code == 'NOT_FOUND':
                continue
            raise
        if cap.get('originalToolName') != 'execute_budget_query' or str(cap.get('captureState', '')).upper() not in ('SUCCESS','SUCCEEDED'):
            continue
        try:
            source_rows = observations(receipt_from_capture(cap))
        except AnalysisError:
            continue
        for row in source_rows:
            dims = row['dimensions']
            period, scene = dims.get('DATATIME'), dims.get('MD_SCENE')
            if period not in monthly | remaining | {annual} or scene not in ('ACTUAL','FORECAST'):
                continue
            if _source_metric(row, metric) not in {label for k,label in (row.get('dimensionNames') or {}).items() if k not in SYSTEM_DIMENSIONS}:
                continue
            key = coordinate(row)
            if not all(key[:4]):
                continue
            anchors[key] = (ref, row)
            if not ((period in monthly and scene == 'ACTUAL') or (scene == 'FORECAST' and (period == annual or period in remaining))):
                continue
            key = _key(row)
            if key in rows and any(row.get(f) != rows[key][1].get(f) for f in ('value','valueState','unit','scale')):
                return
            rows[key] = ref, row
    if len(anchors) != 1:
        return
    identity, (anchor_ref, anchor) = next(iter(anchors.items()))
    closed = {r['dimensions']['DATATIME'] for _,r in rows.values() if r['dimensions']['MD_SCENE'] == 'ACTUAL'}
    if closed != monthly:
        first = {'type':'MONTH', 'year':year, 'period':1}
        ref, extra = await _read_forecast(turn, anchor, anchor_ref, _source_metric(anchor, metric),
            {'kind':'RANGE','start':first,'end':{**first,'period':end}}, f'{year}年1—{end}月', 'QUERY', scene='实际数')
        actual = [r for r in extra if coordinate(r) == identity and r['dimensions'].get('MD_SCENE') == 'ACTUAL']
        if len(actual) != len(monthly) or {r['dimensions']['DATATIME'] for r in actual} != monthly:
            return
        for r in actual:
            key = _key(r)
            if key in rows and any(r.get(f) != rows[key][1].get(f) for f in ('value','valueState','unit','scale')):
                return
            rows[key] = ref, r
    if not any(r['dimensions']['DATATIME'] == annual for _,r in rows.values()):
        key = [year, end, metric, anchor_ref]
        saved = state.get('closingAnnualRead') or {}
        if saved.get('key') == key:
            ref = saved['captureRef']
            extra = observations(receipt_from_capture(turn.service.store.get_capture(turn.service.owner, ref)))
        else:
            ref, extra = await _read_forecast(turn, anchor, anchor_ref, _source_metric(anchor, metric),
                {'kind':'PERIOD','start':{'type':'YEAR','year':year}}, f'{year}年', 'PREPARE_MATERIALS')
        extra = [r for r in extra if r['dimensions'].get('DATATIME') == annual and r['dimensions'].get('MD_SCENE') == 'FORECAST'
                 and coordinate(r) == identity]
        if len(extra) != 1:
            return
        rows[_key(extra[0])] = ref, extra[0]
        state['closingAnnualRead'] = {'key':key, 'captureRef':ref, 'asOf':f'{year}Y{end:04}',
                                      'bindingRef':identity[0], 'measureCode':identity[1], 'dimensions':dict(identity[-1]),
                                      'valueState':extra[0]['valueState'], 'value':extra[0]['value']}
    return await _projection(turn, [(ref,[r]) for ref,r in rows.values()], metric=metric,
                             requested_months=set(range(end+1,13)), previous_scope=scope if prior_context else None)


async def prepare_current_closing(turn):
    """Use a completed source as the locator when separately requested calendar operands are missing."""
    state = turn.state
    if (state.get('closingForecast') or not (state.get('queryIntent') or {}).get('metric')
            or state.get('executionPolicy', {}).get('sourceQueries') is False or not closing_calendar(state)):
        return
    refs = list(dict.fromkeys(state.get('queryCaptureRefs', ())))
    if not refs or refs == state.get('closingReadAttempt'):
        return
    state['closingReadAttempt'] = refs
    await recover_closing_inputs(turn, {'captureRefs':refs})


async def _projection(turn, sources, *, metric=None, requested_months=None, previous_scope=None):
    state = turn.state
    captures = {}
    annual, actual, forecast = [], [], []
    for ref, rows in sources:
        if not rows:
            return
        for row in rows:
            dims = row['dimensions']
            period, scene = dims.get('DATATIME', ''), dims.get('MD_SCENE')
            if scene == 'FORECAST' and period.endswith('N0001'):
                annual.append(row)
            elif re.fullmatch(r'\d{4}Y00(?:0[1-9]|1[0-2])', period) and scene in ('ACTUAL', 'FORECAST'):
                (actual if scene == 'ACTUAL' else forecast).append(row)
            else:
                return
            captures[row['ref']] = ref
    if len(annual) != 1 or not actual:
        return
    target = annual[0]
    year = target['dimensions']['DATATIME'][:4]
    closed = {r['dimensions']['DATATIME'] for r in actual}
    months = [year + f'Y{i:04}' for i in range(1,13)]
    cutoff = len(closed)
    outstanding = set(range(cutoff+1, 13))
    if (not 0 < cutoff < 12 or closed != set(months[:cutoff])
            or requested_months is not None and requested_months != outstanding):
        return
    refs = list(dict.fromkeys(captures.values()))
    previous = state.get('closingForecast')
    if previous and previous.get('operandRefs', previous['sourceRefs']) == refs:
        return previous
    operand_refs = refs.copy()
    # The common term is bound by every selected comparison receipt. The broader
    # intent may carry a display name that combines the form and the member.
    metric = _source_metric(target, metric or (state.get('queryIntent') or {}).get('metric'))
    if {r['dimensions'].get('DATATIME') for r in forecast} != set(months[cutoff:]):
        if requested_months is None:
            question = state.get('request', '')
            quote = (state.get('comparisonPlan') or {}).get('calculationQuote')
            if (declared_closing_calendar(state.get('comparisonPlan') or {}, question) != (int(year), cutoff)
                    and _closing_months(question, outstanding, calculation_quote=quote) != outstanding):
                return
        first = {'type':'MONTH', 'year':int(year), 'period':cutoff+1}
        period = ({'kind':'PERIOD','start':first} if cutoff == 11 else
                  {'kind':'RANGE','start':first,'end':{**first,'period':12}})
        caption = f'{year}年{cutoff+1}月' if cutoff == 11 else f'{year}年{cutoff+1}—12月'
        ref, read_rows = await _read_forecast(turn, target, captures[target['ref']], metric, period, caption, 'QUERY')
        confirmed = {_key(r): (r.get('valueState'), r.get('value'), r.get('unit'), r.get('scale')) for r in read_rows}
        if not read_rows or any(confirmed.get(_key(r)) != (r.get('valueState'), r.get('value'), r.get('unit'), r.get('scale')) for r in forecast):
            return
        forecast = read_rows
        refs = list(dict.fromkeys([*refs, ref]))
    if {r['dimensions'].get('DATATIME') for r in forecast} != set(months[cutoff:]):
        return
    if not target.get('periodAggregation'):
        # A value-only read can omit form relationships. Request the annual
        # cell's native structure once, keeping the requested value scenario.
        period = {'kind':'PERIOD','start':{'type':'YEAR','year':int(year)}}
        proof_ref, rows = await _read_forecast(turn, target, captures[target['ref']], metric, period,
                                               year + '年', 'PREPARE_MATERIALS')
        matches = [r for r in rows if _key(r) == _key(target) and (r.get('periodAggregation') or {}).get('ruleSource')]
        if len(matches) != 1:
            return
        target = {**target, 'periodAggregation':matches[0]['periodAggregation']}
    else:
        proof_ref = captures[target['ref']]
    try:
        amount = remaining_forecast(target, actual, actual_scenario='ACTUAL',
                                    as_of_period=months[cutoff-1], monthly_forecasts=forecast)
        unit, factor = base_unit(target)
        filed = {r['dimensions']['DATATIME']:str(Decimal(str(r['value'])) * base_unit(r, target)[1] / factor)
                 for r in forecast if r['valueState'] == 'PRESENT'}
        actual_by_period = {r['dimensions']['DATATIME']:str(Decimal(str(r['value'])) * base_unit(r, target)[1] / factor)
                            for r in actual}
        actual_total = sum(Decimal(value) for value in actual_by_period.values())
    except (ValueError, ArithmeticError, TypeError):
        return
    projection = {'sourceRefs':refs, 'operandRefs':operand_refs, 'proofRef':proof_ref, 'periods':months[cutoff:], 'asOf':months[cutoff-1],
                  'annual':str(target['value']), 'actual':str(actual_total), 'actualByPeriod':actual_by_period,
                  'formName':target.get('formName'), 'taskName':target.get('taskName'),
                  'sourceMetric':_source_metric(target, metric),
                  'organization':(target.get('dimensionNames') or {}).get('MD_ORG'), 'value':str(amount['value']),
                  'unit':target.get('unit') or unit, 'method':amount['method'], 'filed':filed,
                  'scope':{field:(previous_scope if previous_scope is not None else state.get('queryIntent') or {}).get(field)
                           for field in ('metric','form','population','task')},
                  'rule':target.get('periodAggregation')}
    if previous_scope is None:
        state['closingForecast'] = projection
    return projection


def reviewed_forecast_wording(text, forecast):
    """Keep the verified scenario when a sentence explicitly labels the closing amount by its method."""
    if not forecast or forecast.get('method') != 'ANNUAL_FORECAST_LESS_ACTUALS':
        return text

    def clarify(match):
        sentence = match.group()
        if '预计' not in sentence or sentence.lstrip().startswith('|'):
            return sentence
        return re.sub(r'([，,；;：:]\s*)(?:属于|性质为|情景为|归为)\s*[“「]?(?:推算|倒算|测算|计算)(?:值|数)[”」]?(?=\s*[,，。；;：:]|\s*$)',
                      r'\1业务情景为预计数', sentence)

    return re.sub(r'[^。！？\n]+', clarify, text)


def brief(projection, *, monthly=False):
    precision = max(2, *(-Decimal(v).normalize().as_tuple().exponent for v in
                        [projection['value'], projection['annual'], projection['actual'], *projection['filed'].values()]))
    def money(value):
        return f'{Decimal(value):,.{precision}f}'
    unit = projection['unit']
    end = int(projection['asOf'][-2:])
    total = Decimal(projection['value'])
    filed = projection['filed']
    periods = projection['periods']
    period_label = f'{int(periods[0][-2:])} 月' if len(periods) == 1 else f'{end + 1}—12 月'
    if projection['method'] == 'FILED_FORECAST':
        label = '表内预计' if len(periods) == 1 else '表内预计合计'
        lines = [f'{period_label}{label} **{money(total)} {unit}**。']
    else:
        label = f'{period_label}预计' if len(periods) == 1 else f'{period_label}预计合计'
        lines = [f"全年预计 {money(projection['annual'])} {unit}，1—{end} 月实际累计 {money(projection['actual'])} {unit}，"
                 f"按两者之差计算，{label}为 **{money(total)} {unit}**。"]
    missing = [p for p in periods if p not in filed]
    if not monthly:
        if missing:
            lines.append('表内预计数未填的月份为 ' + '、'.join(str(int(p[-2:])) for p in missing) + ' 月。')
        return '\n\n'.join(lines)
    remaining = total - sum(Decimal(v) for v in filed.values())
    suggestions = allocate_periods(remaining, dict.fromkeys(missing, 1), places=precision) if missing else {}
    if len(missing) == 1:
        lines.append('扣除其他月份已填的预计后，余额就是这个月的预计金额。')
    elif suggestions:
        lines.append(f'尚待分配的金额为 {money(remaining)} {unit}。下表给出等额建议。采用其他业务权重时，'
                     '将舍入尾差分配到未填月份，各月建议也应合计到这笔金额。')
    heading = '余额对应的预计' if len(missing) == 1 else '分月建议'
    lines.extend(['', f'| 月份 | 表内预计（{unit}） | {heading}（{unit}） |','|---|---:|---:|'])
    for period in periods:
        lines.append(f"| {int(period[-2:])} 月 | {money(filed[period]) if period in filed else '未填'} | "
                     f"{money(suggestions[period]) if period in suggestions else '—'} |")
    return '\n'.join(lines)


def monthly_advice_requested(state):
    """A successful lookup of filed amounts discharges only the read part of a monthly recommendation."""
    request = re.sub(r'\s+', '', state.get('request', ''))
    if (state.get('executionPolicy', {}).get('computations') is False or '月' not in request
            or re.search(r'(?:不用|无需|不必|不要|不需要)(?:给出?|做|提供)?(?:任何)?(?:建议|分配|分摊|拆分)', request)):
        return False
    return bool(re.search(r'建议数|建议值|建议金额|分月建议', request) or
                re.search(r'建议|分配|分摊|拆分', request) and re.search(r'已填|表内|已报|填报|未填', request))


def verified_closing_summary(state):
    """Deliver an independently verified closing calculation once it covers the requested scope."""
    if not (state.get('closingForecast') or state.get('forecastFollowup')):
        return
    if (state.get('backgroundEvidenceErrors') or state.get('blocked') or state.get('scopeEdits')
            or state.get('executionPolicy', {}).get('computations') is False):
        return
    request = state.get('request', '')
    if (any(o.get('capability') != 'VALUES' for o in state.get('objectives', ()))
            or re.search(r'报告|图表|折线|柱状|占比|同比|环比|排名|原因|构成|对比|比较|权重|历史|两版|方案|按.{1,8}(?:拆|分)|万元|亿元|整元', request)):
        return
    monthly = bool(state.get('forecastFollowup') and monthly_advice_requested(state))
    forecast = state.get('forecastFollowup') if monthly else state.get('closingForecast')
    if not forecast or not forecast.get('proofRef') or not forecast.get('sourceRefs'):
        return
    if not monthly:
        calendar = closing_calendar(state)
        if not calendar or forecast.get('asOf') != f'{calendar[0]}Y{calendar[1]:04}' or monthly_advice_requested(state):
            return
    scope = forecast.get('scope') or {}
    intent = state.get('queryIntent') or {}
    if (any(scope.get(k) and intent.get(k) and scope[k] != intent[k] for k in ('metric','form','population','task'))
            and (not monthly or not _followup_context(state, forecast))):
        return
    title = ' · '.join(dict.fromkeys(str(s) for s in
              (forecast.get('organization') or scope.get('population'), forecast.get('taskName'),
               forecast.get('formName') or scope.get('form'), forecast.get('sourceMetric') or scope.get('metric')) if s))
    text = brief(forecast, monthly=monthly)
    end = int(forecast['asOf'][-2:])
    if not monthly:
        if forecast['method'] == 'FILED_FORECAST':
            text = (f"全年预计 {Decimal(forecast['annual']):,f} {forecast['unit']}，"
                    f"1—{end} 月实际累计 {Decimal(forecast['actual']):,f} {forecast['unit']}。\n\n" + text)
        actuals = forecast.get('actualByPeriod') or {}
        if re.search(r'逐月|每月|各月|明细', request):
            if len(actuals) != end:
                return
            text += '\n\n| 时期 | 实际数（' + forecast['unit'] + '） |\n|---|---:|\n' + '\n'.join(
                f'| {int(period[-2:])} 月 | {Decimal(value):,f} |' for period,value in sorted(actuals.items()))
    refs = list(dict.fromkeys([*forecast['sourceRefs'], forecast['proofRef']]))
    return {'status':'DIRECT','semanticReview':'NOT_REVIEWED','deliveryStatus':'VERIFIED_FORECAST',
            'issues':[],'deliveredCaptureRefs':refs,'answer':(title + '\n\n' if title else '') + text}


def _followup_context(state, material=None, *, locating=False):
    if (state.get('mode') not in ('DIRECT','ANALYSIS','REPORT') or not monthly_advice_requested(state)
            or state.get('followupContext', {}).get('mode') == 'NEW'
            or state.get('scopeEdits') or state.get('queryTargets')
            or any(o.get('capability') != 'VALUES' for o in state.get('objectives', ()))):
        return
    selected = set(state.get('selectedContextRefs', []))
    if not selected and state.get('activeBusinessContextRef'):
        selected.add(state['activeBusinessContextRef'])
    records = [r for r in state.get('businessContexts', ()) if r['contextRef'] in selected]
    if len(records) != 1:
        return
    record = records[0]
    pending_calendar = None
    if record.get('kind') == 'PENDING':
        if (record['contextRef'] not in state.get('selectedContextRefs', ())
                or state.get('followupContext', {}).get('mode') != 'CONTINUE'):
            return
        pending_calendar = closing_calendar(record)
        if not pending_calendar:
            return
    elif record.get('kind') != 'DELIVERED':
        return
    previous = material or record.get('closingForecast') or {}
    scope = {**record.get('intent', {}), **{k:v for k,v in previous.get('scope', {}).items() if v}}
    for field, origin in (('form','formName'), ('population','organization'), ('task','taskName')):
        if previous.get(origin):
            scope[field] = previous[origin]
    intent = state.get('queryIntent') or {}
    from .dimension_scopes import scenario_name
    scene = scenario_name(intent.get('scenario'))
    if scene and scene != '预计' and (scene in ('实际','预算') or intent.get('scenario') != record.get('intent', {}).get('scenario')):
        return
    from .scope_changes import qualified_member_caption
    metrics = {m for m in (scope.get('metric'), previous.get('sourceMetric')) if m}
    if intent.get('metric') and any(qualified_member_caption(m, scope.get('form'), intent['metric']) for m in metrics):
        metrics.add(intent['metric'])
    if previous or not locating:
        if intent.get('metric') and metrics and intent['metric'] not in metrics:
            return
    elif (pending_calendar and intent.get('metric') and intent['metric'] not in metrics
          and intent['metric'] not in record.get('request', '')):
        return
    if any(intent.get(k) and scope.get(k) and intent[k] != scope[k] for k in ('form','population','task')):
        return
    request = re.sub(r'\s+', '', state.get('request', ''))
    if re.search(r'同比|环比|走势|原因|图|报告|占比|节奏|季节|权重|历史|合同|单价|按.{1,8}(?:拆|分)|万元|亿元|整元', request):
        return
    months = {int(m) for m in re.findall(r'(?<!\d)(\d{1,2})月', request)}
    for start, end in re.findall(r'(?<!\d)(\d{1,2})月?[-—–至到~～](\d{1,2})月', request):
        months.update(range(int(start), int(end)+1))
    if not months and record.get('closingForecast') and re.search(r'剩余|余下|未填|各月|逐月|分别', request):
        months = {int(p[-2:]) for p in record['closingForecast']['periods']}
    plan = state.get('comparisonPlan')
    if plan and (previous or not locating):
        expected = set(previous.get('periods', ()))
        common = metrics | {scope.get(field) for field in ('form', 'population', 'task')}
        if any(term.strip('《》') not in common and scenario_name(term) != '预计' for term in plan.get('shared', ())):
            return
        covered = set()
        for item in plan.get('items', ()):
            period = item.get('periodRequest') or {}
            first, last = period.get('start') or {}, period.get('end') or period.get('start') or {}
            terms = item.get('terms') or []
            if (len(terms) != 1 or terms[0] not in metrics or item.get('form') not in (None, scope.get('form'))
                    or item.get('task') not in (None, scope.get('task'))
                    or item.get('dimensions') or item.get('sourceRef') or item.get('contextRef')
                    or scenario_name(item.get('scenario')) != '预计' or period.get('kind') not in ('PERIOD','RANGE')
                    or first.get('type') != 'MONTH' or last.get('type') != 'MONTH'
                    or first.get('year') != last.get('year') or not isinstance(first.get('year'), int)
                    or not all(type(p.get('period')) is int and 1 <= p['period'] <= 12 for p in (first,last))):
                return
            covered.update(f"{first['year']}Y{n:04}" for n in range(first['period'],last['period']+1))
        if not expected or covered != expected:
            return
    years = set(re.findall(r'(\d{4})年', request))
    if pending_calendar:
        year, end = pending_calendar
        if months != set(range(end + 1, 13)) or years - {str(year)}:
            return
    if months and months <= set(range(1,13)):
        return record, months, years


def followup(state):
    context = _followup_context(state)
    if context:
        record, months, years = context
        forecast = record.get('closingForecast')
        if (forecast and years <= {forecast['asOf'][:4]} and months == {int(p[-2:]) for p in forecast['periods']}):
            return forecast


async def followup_material(turn):
    """A reviewed answer and a prepared comparison can establish the same closing forecast."""
    state = turn.state
    context = _followup_context(state, locating=True)
    if not context:
        return
    record, months, years = context
    if record.get('kind') == 'PENDING':
        refs = record.get('executionCaptureRefs') or record.get('captureRefs', [])
        projection = await recover_closing_inputs(turn, {'captureRefs': refs}, prior_context=record)
        if projection and _followup_context(state, projection):
            return projection
        return
    if record.get('closingForecast'):
        return followup(state)
    from .adapters.budget_v2 import receipt_from_capture
    selected = {}
    for ref in dict.fromkeys(record.get('executionCaptureRefs') or record.get('captureRefs', [])):
        try:
            cap = turn.service.store.get_capture(turn.service.owner, ref)
        except AnalysisError as exc:
            if exc.code == 'NOT_FOUND':
                return
            raise
        if (cap.get('originalToolName') != 'execute_budget_query'
                or str(cap.get('captureState','')).upper() not in ('SUCCESS','SUCCEEDED')):
            continue
        try:
            rows = observations(receipt_from_capture(cap))
        except AnalysisError:
            return
        for row in rows:
            dims = row['dimensions']
            period, scene = dims.get('DATATIME', ''), dims.get('MD_SCENE')
            if scene not in ('ACTUAL', 'FORECAST'):
                continue
            if re.fullmatch(r'\d{4}Y00(?:0[1-9]|1[0-2])', period):
                if (int(period[-2:]) in months) != (scene == 'FORECAST'):
                    continue
            elif not (scene == 'FORECAST' and re.fullmatch(r'\d{4}N0001', period)):
                continue
            key = _key(row)
            if not all(key[:4]) or years and row['dimensions'].get('DATATIME','')[:4] not in years:
                return
            if key in selected:
                old = selected[key][1]
                if any(row.get(k) != old.get(k) for k in ('value','valueState','unit','periodMode')):
                    return
            if key not in selected or row.get('periodAggregation'):
                selected[key] = (ref, row)
    previous = record.get('intent', {})
    projection = await _projection(turn, ((ref, [row]) for ref, row in selected.values()), metric=previous.get('metric'),
                                   requested_months=months, previous_scope=previous)
    if projection and _followup_context(state, projection):
        return projection

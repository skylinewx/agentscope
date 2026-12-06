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

    if not isinstance(question, str) or not isinstance(intent, dict) or not isinstance(objectives, list) or len(objectives) != 2:
        return None
    metric = intent.get('metric')
    common = [intent.get('form'), intent.get('population')]
    if intent.get('task'):
        common.append(intent['task'])
    if (not all(isinstance(word, str) and word and word in question for word in [metric, *common])
            or any(not isinstance(goal, dict) or goal.get('capability') != 'VALUES'
                   or goal.get('subjectText') != metric or not isinstance(goal.get('question'), str)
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
    return {'items': items, 'shared': common, 'calculationQuote': closing.group()}, [forecasts[0], actuals[0]]


def closing_source_facts(state, facts, contexts):
    """Keep only the requested calendar/scenario cells when a closing analysis stops early."""
    from .business_tables import source_data_period

    explicit_plan = state.get('comparisonPlan')
    if explicit_plan and not explicit_plan.get('objectiveBindings'):
        return facts
    pair = closing_value_plan(state.get('request', ''), state.get('queryIntent'), state.get('objectives'))
    if not pair:
        return facts
    _, actual = pair[0]['items']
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


async def _read_forecast(turn, target, ref, metric, period, caption, purpose):
    from .allocation_material import _member_request
    from .adapters.budget_v2 import receipt_from_capture
    if (not metric or not turn.service.allocation_reader
            or turn.state.get('executionPolicy', {}).get('sourceQueries') is False):
        return None, []
    query = _member_request([target], [metric], caption, period, '预计数')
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


async def prepare(turn, plan):
    from .query_comparison import matching_sources
    state = turn.state
    question = state.get('request', '')
    if (state.get('mode') not in ('DIRECT', 'ANALYSIS', 'REPORT')
            or state.get('mode') != 'DIRECT' and not plan.get('calculationQuote')
            or state.get('executionPolicy', {}).get('computations') is False
            or re.search(r'(?:仅|只)(?:查|取|列|看)(?:原表|表内|表中)|不(?:用|要|需)(?:推算|计算|估算)', question)):
        return
    sources = matching_sources(turn, plan)
    if len(sources) != len(plan['items']):
        return
    terms = {tuple(i.get('terms', ())) for i in plan['items']}
    common = next(iter(terms)) if len(terms) == 1 else ()
    return await _projection(turn, [(s.capture_ref, observations(s.selected_receipt)) for s in sources.values()],
                             metric=common[0] if len(common) == 1 else None)


async def _projection(turn, sources, *, metric=None, requested_months=None):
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
    if not forecast:
        if requested_months is None:
            question = state.get('request', '')
            quote = (state.get('comparisonPlan') or {}).get('calculationQuote')
            if _closing_months(question, outstanding, calculation_quote=quote) != outstanding:
                return
        first = {'type':'MONTH', 'year':int(year), 'period':cutoff+1}
        period = ({'kind':'PERIOD','start':first} if cutoff == 11 else
                  {'kind':'RANGE','start':first,'end':{**first,'period':12}})
        caption = f'{year}年{cutoff+1}月' if cutoff == 11 else f'{year}年{cutoff+1}—12月'
        ref, forecast = await _read_forecast(turn, target, captures[target['ref']], metric, period, caption, 'QUERY')
        if not forecast:
            return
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
        actual_total = sum(Decimal(str(r['value'])) * base_unit(r, target)[1] / factor for r in actual)
    except (ValueError, ArithmeticError, TypeError):
        return
    projection = {'sourceRefs':refs, 'operandRefs':operand_refs, 'proofRef':proof_ref, 'periods':months[cutoff:], 'asOf':months[cutoff-1],
                  'annual':str(target['value']), 'actual':str(actual_total), 'value':str(amount['value']),
                  'unit':target.get('unit') or unit, 'method':amount['method'], 'filed':filed,
                  'scope':{field:(state.get('queryIntent') or {}).get(field) for field in ('metric','form','population','task')},
                  'rule':target.get('periodAggregation')}
    state['closingForecast'] = projection
    return projection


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
        label = f'{period_label}预计' if len(periods) == 1 else '剩余期间预计合计'
        lines = [f"全年预计 {money(projection['annual'])} {unit}，1—{end} 月实际累计 {money(projection['actual'])} {unit}，"
                 f"按两者之差计算，{label}为 **{money(total)} {unit}**。"]
    missing = [p for p in periods if p not in filed]
    if not monthly:
        if missing:
            lines.append('表内尚无预计数的月份为 ' + '、'.join(str(int(p[-2:])) for p in missing) + ' 月。')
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


def _followup_context(state):
    if (state.get('mode') not in ('DIRECT','ANALYSIS','REPORT') or not monthly_advice_requested(state)
            or state.get('followupContext', {}).get('mode') == 'NEW'
            or state.get('scopeEdits') or state.get('queryTargets') or state.get('comparisonPlan')
            or any(o.get('capability') != 'VALUES' for o in state.get('objectives', ()))):
        return
    selected = set(state.get('selectedContextRefs', []))
    if not selected and state.get('activeBusinessContextRef'):
        selected.add(state['activeBusinessContextRef'])
    records = [r for r in state.get('businessContexts', ()) if r['contextRef'] in selected]
    if len(records) != 1 or records[0].get('kind') != 'DELIVERED':
        return
    record = records[0]
    scope = (record.get('closingForecast') or {}).get('scope', record.get('intent', {}))
    intent = state.get('queryIntent') or {}
    from .dimension_scopes import scenario_name
    scene = scenario_name(intent.get('scenario'))
    if scene and scene != '预计' and (scene in ('实际','预算') or intent.get('scenario') != record.get('intent', {}).get('scenario')):
        return
    if any(intent.get(k) and scope.get(k) and intent[k] != scope[k] for k in ('metric','form','population','task')):
        return
    request = re.sub(r'\s+', '', state.get('request', ''))
    if re.search(r'同比|环比|走势|原因|图|报告|占比|节奏|季节|权重|历史|合同|单价|按.{1,8}(?:拆|分)|万元|亿元|整元', request):
        return
    months = {int(m) for m in re.findall(r'(?<!\d)(\d{1,2})月', request)}
    for start, end in re.findall(r'(?<!\d)(\d{1,2})月?[-—–至到~～](\d{1,2})月', request):
        months.update(range(int(start), int(end)+1))
    if months and months <= set(range(1,13)):
        return record, months, set(re.findall(r'(\d{4})年', request))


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
    context = _followup_context(state)
    if not context:
        return
    record, months, years = context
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
            if row['dimensions'].get('MD_SCENE') not in ('ACTUAL', 'FORECAST'):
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
    return await _projection(turn, ((ref, [row]) for ref, row in selected.values()), metric=record.get('intent', {}).get('metric'),
                             requested_months=months)

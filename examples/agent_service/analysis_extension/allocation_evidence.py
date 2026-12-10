"""Verify declared monthly allocations against source coordinates and the user's historical window."""
import json
import re
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, localcontext

from .budget_allocation import allocate_periods, base_unit, historical_month_weights
from .business_dataset import row_values
from .dimension_display import form_member_names as annual_member_names
from .member_filters import select_facts
from .models import AnalysisError, digest
from .period_trends import period_code


@contextmanager
def allocation_decimal_context():
    """Keep rounding signals local while preserving the host's numeric settings."""
    with localcontext() as context:
        context.clear_flags()
        yield


def _compares_history(request):
    return bool(re.search(r'历史(?:占比)?(?:版|方案)', request)
                and re.search(r'差(?:多少|额|异|别|距)|相差|变动|对比|比较|(?:跟|和|与).{0,14}比', request))


def previous_allocation_window(state):
    """Read the instruction behind an explicitly referenced historical allocation."""
    if not _compares_history(state.get('request', '')):
        return None
    history = state.get('businessContexts') or []
    if (state.get('followupContext') or {}).get('mode') == 'NEW':
        return None
    selected = state.get('selectedContextRefs') or []
    if selected:
        history = [ctx for ctx in history if ctx.get('contextRef') in selected]
        if len(history) != 1:
            return None
    if not history:
        return None
    previous = history[-1]
    if previous.get('allocationWindow'):
        return previous['allocationWindow']
    return requested_allocation_history(previous.get('request') or '')


def allocation_operand_window(state, spec, inputs, active):
    """Use a separately selected historical input series to rebuild the comparison plan."""
    if not active or not spec:
        return active
    previous = None
    if spec.get('method') == 'HISTORY_SHARE':
        previous = active.get('comparisonHistoryWindow') or previous_allocation_window(state)
    if spec.get('referenceBasis') == 'PREVIOUS':
        if not previous:
            raise AnalysisError('ALLOCATION_PERIOD', '重建对照版前，请选择该版已交付的月表及参考期间。')
        return {**previous, 'requiredMethod': 'HISTORY_SHARE'}
    if spec.get('referenceBasis') == 'CURRENT' or ('referencePeriods' in active and not spec.get('historyPeriod')):
        return active
    if previous and same_reference_window(previous, active):
        previous = None
    if caption := spec.get('historyPeriod'):
        if caption == active.get('quote'):
            return active
        if previous and caption == previous.get('quote'):
            return {**previous, 'requiredMethod': 'HISTORY_SHARE'}
        periods = declared_months(caption, caption)['periods']
        if periods == active['periods']:
            return active
        if previous and periods == previous['periods']:
            return {**previous, 'requiredMethod': 'HISTORY_SHARE'}
        raise AnalysisError('ALLOCATION_PERIOD', '本版采用本轮选定时期和情景的金额。对照版的逐月原值从 baseline 读取。',
                            {'method': spec.get('method'), 'historyPeriod': active['quote'],
                             'periods': active['periods'], 'next': '使用本轮已确认的参考期间和情景准备输入。'})
    if previous:
        historical = {p for row in inputs if actual_scene((row.get('dimensions') or {}).get('MD_SCENE'), [row])
                      and (p := period_code(row['dimensions'].get('DATATIME'))) and p[4] == 'Y'}
        if historical and historical <= set(previous['periods']):
            return {**previous, 'requiredMethod': 'HISTORY_SHARE'}
        if historical.intersection(previous['periods']) and historical.intersection(active['periods']):
            raise AnalysisError('ALLOCATION_PERIOD', '已选输入包含两版的月度金额。用 monthlyPlan.referenceBasis 选择本轮或对照版的依据。',
                                {'choices': [previous['quote'], active['quote']], 'requiresSourceQuery': False})
    return active


def declared_months(quote, question):
    from .budget_period_selection import source_period_text
    if isinstance(quote, str) and quote.lstrip().startswith('['):
        try:
            quoted_periods = json.loads(quote)
        except ValueError:
            quoted_periods = None
        if isinstance(quoted_periods, list) and quoted_periods and all(isinstance(p, str) for p in quoted_periods):
            quote = quoted_periods
    if isinstance(quote, list) and quote:
        parts = [declared_months(part, question) for part in quote]
        return {'quote': '、'.join(p['quote'] for p in parts),
                'periods': sorted({m for p in parts for m in p['periods']})}
    source = source_period_text(quote, question)
    if not source:
        raise AnalysisError('ALLOCATION_PERIOD', '请引用本轮明确的历史期间原文。')
    # Granularity qualifies the requested series; the application period is the dated span.
    source = re.sub(r'(?:逐月|各月|按月|月度)\s*$', '', source).rstrip()
    text = ''.join(source.split())
    compact = ''.join(question.split())
    month = r'(?:0?[1-9]|1[0-2])'
    year = r'(?:19|20)\d{2}'
    separator = r'[-—–至到~～]'
    dates = set()

    def add(y, first, last):
        if not 1 <= first <= last <= 12:
            raise AnalysisError('ALLOCATION_PERIOD', '历史月份必须处于该年度的 1 至 12 月。')
        dates.update(f'{y}Y{m:04d}' for m in range(first, last + 1))

    for item in re.split(r'[、,，]|以及|和|与|及', text):
        if re.fullmatch(year, item) and '年' in text:
            item += '年'
        cross = re.fullmatch(fr'({year})年(?:({month})月)?{separator}({year})年(?:({month})月)?', item)
        if cross:
            y, start, y2, end = cross.groups()
            if (int(y), int(start or 1)) > (int(y2), int(end or 12)):
                raise AnalysisError('ALLOCATION_PERIOD', '历史时间范围的起点应早于终点。')
            for current in range(int(y), int(y2)+1):
                add(current, int(start or 1) if current == int(y) else 1, int(end or 12) if current == int(y2) else 12)
            continue
        match = re.fullmatch(fr'({year})年(?:度?(?:全年)?|前({month})个月|({month})月?{separator}({month})月|'
                             fr'([上下])半年|第?([一二三四1-4])季度|({month})月)', item)
        if not match or (re.fullmatch(year+'年', item) and
                re.search(re.escape(item) + r'(?:前\d+个月|\d+月|[上下]半年|第?[一二三四1-4]季度)', compact)):
            raise AnalysisError('ALLOCATION_PERIOD', '请引用完整的历史年度、季度或起止月。')
        y, through, first, last, half, quarter, one = match.groups()
        if half:
            add(y, 1 if half == '上' else 7, 6 if half == '上' else 12)
        elif quarter:
            q = int(quarter.translate(str.maketrans('一二三四','1234')))
            add(y, q*3-2, q*3)
        else:
            add(y, int(first or one or 1), int(last or through or one or 12))
    return {'quote': source, 'periods': sorted(dates)}



def requested_allocation_history(question):
    """Recover one explicitly dated actual series for a requested annual-to-monthly plan."""
    compact = ''.join(question.split())
    annual_amount = re.search(r'(?:年度|全年)(?:预算|额度|目标)|年预算', compact)
    allocation = annual_amount and re.search(r'(?:拆[分到成解]?|分摊|分配|分解|分到)[^。！？；，,]*?月|'
                                              r'(?:按月|分月|逐月|各月)[^。！？；，,]{0,18}(?:拆分|分摊|分配|分解)', compact)
    budget_advice = (re.search(r'(?:月度|分月|逐月)预算', compact)
                     and re.search(r'建议数|编制建议|分月建议|建议方案', compact))
    monthly_table = (annual_amount and re.search(r'月表|逐月明细', compact)
                     and re.search(r'(?:实际(?:支出|发生额)?|额度)(?:来)?拆|按月分配', compact))
    if not (allocation or budget_advice or monthly_table or continues_allocation(question)):
        return None
    # This date is evidence only when the user associates it with actual spending.
    years = r'(?<!\d)(?:19|20)\d{2}\s*年'
    span = r'(?:\s*(?:全年|前\s*\d{1,2}\s*个\s*月|\d{1,2}\s*月?\s*[—–~～至到-]\s*\d{1,2}\s*月))?'
    term = years + span
    leading = r'(?:(?<!\d)(?:19|20)\d{2}\s*[、，,]\s*)*'
    series = leading + term + r'(?:\s*(?:[、，,和与及]|以及|至|到|[—–~-])\s*' + term + r')*'
    windows = {}
    for match in re.finditer('(' + series + r')\s*(?:的\s*)?(?:(?:各分项|各项|各月|月度|逐月)\s*)*(?:实际|实绩)', question):
        window = declared_months(match[1], question)
        windows.setdefault(tuple(window['periods']), window)
    return next(iter(windows.values())) if len(windows) == 1 else None


def allocation_places(quotas, window, suggested=None):
    """Choose the precision of this plan in the quota unit. Source observations stay exact."""
    declared = {q['dataPrecision'] for q in quotas if q.get('precisionSetting') is True
                and type(q.get('dataPrecision')) is int and 0 <= q['dataPrecision'] <= 16}
    requested = window.get('requestedPlaces', suggested)
    if requested is not None and (type(requested) is not int or not 0 <= requested <= 16):
        raise AnalysisError('ALLOCATION_EVIDENCE', '分月编制精度应为 0 至 16 位小数。')
    if len(declared) > 1:
        if requested is None or requested > min(declared):
            raise AnalysisError('ALLOCATION_EVIDENCE', '所选额度的业务编制精度不同，请分别编制或指定共同适用的精度。')
    if declared and requested is not None and requested > min(declared):
        raise AnalysisError('ALLOCATION_EVIDENCE', '指定的小数位数超过来源允许的编制精度。')
    return requested if requested is not None else next(iter(declared), 2)


def requested_allocation_places(question):
    """Only monthly preparation interprets a requested rounding unit."""
    if re.search(r'(?:整元|取整到元|精确到元|保留整数)', question):
        return 0
    match = re.search(r'(?:保留|精确到)\s*(\d{1,2}|[零一二两三四五六七八九])\s*位小数', question)
    if match:
        value = match[1].replace('两','二')
        return int(value) if value.isascii() else '零一二三四五六七八九'.index(value)
    return None


def quota_unit(quota):
    # This function is used only for annual monetary quotas in a monthly budget plan.
    if (not quota.get('unit') and quota.get('dimensions', {}).get('MD_CURRENCY') == 'CNY'
            and quota.get('scale') in (None, '', 1, '1')):
        return '元'
    return quota.get('unit') or ''


def _annual_scope(fact, unit, scale):
    return digest([fact['bindingRef'], fact.get('sourceMeasureCode') or fact.get('measureCode'),
                   fact['dimensions'], unit, scale, str(Decimal(str(fact['value'])).normalize())])


def annual_scope(fact):
    unit, scale = fact.get('unit'), fact.get('scale')
    # Matching quota identities only. Keep the currency, raw amount and source unit on the original observation.
    if fact['dimensions'].get('MD_CURRENCY') == 'CNY' and unit in (None, '', '元') and scale in (None, '', 1, '1'):
        unit, scale = '元', '1'
    return _annual_scope(fact, unit, scale)


def comparable_quota(fact):
    dims = fact['dimensions']
    base, factor = base_unit(fact)
    return digest([fact['bindingRef'], fact.get('sourceMeasureCode') or fact.get('measureCode'),
                   {k:v for k,v in dims.items() if k != 'MD_MGRVER'}, base, str(factor.normalize())])


def stored_quota_coordinates(proof, artifact):
    scopes = stored_quota_scopes(proof, artifact)
    saved = proof.get('quotaCoordinates') or {}
    if scopes and saved.keys() == scopes.keys() and all(saved.values()):
        return saved
    by_scope = {key: member for member, key in scopes.items()}
    recovered = {}
    for rows in [artifact.get('facts', ()), *(run.get('inputRecords', ()) for run in artifact.get('pythonRuns', ()))]:
        for row in rows:
            if (row.get('bindingRef') and row.get('valueState') == 'PRESENT' and
                    re.fullmatch(r'\d{4}N\d{4}', (row.get('dimensions') or {}).get('DATATIME') or '')):
                member = by_scope.get(annual_scope(row))
                if member is not None:
                    recovered[member] = comparable_quota(row)
    return recovered if recovered.keys() == scopes.keys() else {}


def comparable_scopes(proof, prior_proof, prior):
    if stored_quota_scopes(prior_proof, prior) == proof.get('annualScopes'):
        return True
    coords = proof.get('quotaCoordinates')
    return bool(proof.get('compareQuotaChanges') and coords and coords == stored_quota_coordinates(prior_proof, prior))


def stored_quota_scopes(proof, artifact):
    """Read earlier quota fingerprints using the annual facts saved with that calculation."""
    scopes = proof.get('annualScopes') or {}
    original = set(scopes.values())
    replacements = {}
    for rows in [artifact.get('facts', []), *(run.get('inputRecords', []) for run in artifact.get('pythonRuns', []))]:
        for fact in rows:
            dims = fact.get('dimensions') or {}
            if (dims.get('MD_CURRENCY') != 'CNY' or not re.fullmatch(r'\d{4}N\d{4}', dims.get('DATATIME') or '')
                    or not fact.get('bindingRef') or fact.get('valueState') != 'PRESENT'):
                continue
            try:
                old = _annual_scope(fact, fact.get('unit'), fact.get('scale'))
                if old in original:
                    replacements[old] = annual_scope(fact)
            except (ValueError, InvalidOperation):
                continue
    return {m: replacements.get(key, key) for m, key in scopes.items()}


def report_plan_refs(artifact, figures, inline_tables=None):
    """Keep authored alternatives and choose one calculation per unrepresented plan."""
    families = {}
    for table in artifact.get('derivedValues', ()):
        proof = table.get('allocationEvidence') or {}
        if not proof.get('annualScopes') or not proof.get('columns') or not table.get('derivedId'):
            continue
        family = (tuple(sorted(stored_quota_scopes(proof, artifact).items())),
                  proof.get('requestedMethod') or proof.get('method'), proof.get('historyPeriod'),
                  tuple(sorted(proof.get('periodScenarios', {}).items())), proof.get('planId'))
        families.setdefault(family, []).append(table['derivedId'])
    cited_refs = set(figures)
    if inline_tables and any(len(attempts) > 1 for attempts in families.values()):
        from .allocation_display import verify_report_tables
        # Match complete authored grids first. The finished document is checked
        # against the selected products after previous-version amounts are bound.
        cited_refs.update(row['valueRef'] for row in verify_report_tables(artifact, inline_tables, find_matches=True)
                          if row.get('completeMonthlyGrid'))
    refs = []
    for outputs in families.values():
        cited = [ref for ref in outputs if ref in cited_refs or 'charts/' + ref + '.svg' in cited_refs]
        refs.extend(cited or outputs[-1:])
    return refs


def report_values(artifact, selected=None):
    """Use the plan identities frozen in the delivered document when revisiting it."""
    values = artifact.get('derivedValues', [])
    if selected is None:
        selected = (artifact.get('freeDocument') or {}).get('allocationOutputRefs')
    if selected is None:
        return values
    refs = set(selected)
    return [value for value in values if not value.get('derivedId') or not value.get('allocationEvidence')
            or not value['allocationEvidence'].get('annualScopes') or not value['allocationEvidence'].get('columns')
            or value['derivedId'] in refs]


def same_reference_window(left, right):
    return (left.get('periods') == right.get('periods') and all(
        allocation_scenario(scene_at(reference_scene(left), p)) == allocation_scenario(scene_at(reference_scene(right), p))
        for p in left['periods']))


def frozen_history_window(proof, basis=None):
    quote = proof.get('historyPeriod', '')
    if 'historyPeriods' in proof:
        result = {'quote': quote, 'periods': list(proof['historyPeriods'])}
    else:
        result = declared_months(quote, quote) if quote else {'quote': '', 'periods': []}
    if 'periodScenarios' in proof:
        result['periodScenarios'] = proof['periodScenarios']
    elif (basis or {}).get('historyScenario'):
        result['periodScenarios'] = dict.fromkeys(result['periods'], allocation_scenario(basis['historyScenario']))
    if 'requestedPlaces' in proof:
        result['requestedPlaces'] = proof['requestedPlaces']
    for key in ('referencePeriods', 'calendarReceipts', 'nonnegativeMonths', 'forecastBalancePeriods'):
        if key in proof:
            result[key] = proof[key]
    return result


def _covers_history(quote, window, basis=None):
    if isinstance(quote, dict):
        try:
            proof = frozen_history_window(quote, basis)
        except AnalysisError:
            return False
        return same_reference_window(proof, window)
    if not quote:
        return False
    try:
        return declared_months(quote, quote)['periods'] == window['periods']
    except AnalysisError:
        return False


def verified_current_plan(artifact, window):
    """Verify a requested revision independently of its historical comparison column."""
    if not window.get('comparisonHistoryPeriod') or window.get('requiredMethods'):
        return False
    current = [v for v in artifact.get('derivedValues', ()) if (v.get('allocationEvidence') or {}).get('method') == 'GUIDED']
    return verified_plan({**artifact, 'derivedValues': current}, {**window, 'comparisonHistoryPeriod': None})


def verified_plan(artifact, window, baselines=()):
    if window.get('componentQuotas'):
        from .allocation_material import component_quota_window
        window = component_quota_window(artifact, window)

    def meets_monthly_constraint(table):
        proof = table['allocationEvidence']
        if not nonnegative_months(window, proof.get('planId')):
            return True
        if not table.get('rows') or not proof.get('columns') or not proof.get('annualScopes'):
            return False
        amounts = plan_values(table, proof['columns'], proof['annualScopes'])
        return bool(amounts) and all(v >= 0 for v in amounts.values())

    def matches_quota_year(table):
        expected = window.get('quotaYear')
        if not expected:
            return True
        proof = table['allocationEvidence']
        years = proof.get('quotaYears')
        if years is None and table.get('rows') and proof.get('columns') and proof.get('annualScopes'):
            years = {period[:4] for _, period in plan_values(table, proof['columns'], proof['annualScopes'])}
        return set(years or ()) == {expected}

    allowed = {(item['analysisRef'], item['outputRef']) for item in baselines}
    archived = {run['runRef']: run.get('allocation') for run in artifact.get('pythonRuns', ()) if run.get('runRef')}
    proofs = [v['allocationEvidence'] for v in artifact.get('derivedValues', [])
              if 'historyPeriod' in (v.get('allocationEvidence') or {})
              and (_covers_history(v['allocationEvidence'], window, archived.get(v.get('pythonRunRef'))) if 'periodScenarios' in window else
                   (v['allocationEvidence']['historyPeriod'] == window['quote'] or
                    window.get('periods') and v['allocationEvidence'].get('historyPeriods') == window['periods']))
              and matches_quota_year(v) and meets_monthly_constraint(v)
              and (not window.get('deliveredOutputRef') or v.get('derivedId') == window['deliveredOutputRef'])
              and (not window.get('periods') or 'historyMonthCount' not in v['allocationEvidence']
                   or v['allocationEvidence']['historyMonthCount'] == len(window['periods']))
              and complete_history_proof(v['allocationEvidence'], required=window.get('requiredMethod') == 'HISTORY_SHARE')]
    def current_members_and_shares(proof):
        members = proof.get('annualScopes') or {}
        labels = proof.get('memberNames') or {}
        names = {code: labels.get(code, code) for code in members}
        if (root := window.get('componentRoot')) and match_quota_members([root], names)[0]:
            return False
        if requested := window.get('requestedMembers'):
            matched, missing = match_quota_members(requested, names)
            if missing or matched != members.keys():
                return False
        required, missing = match_quota_members(window.get('shareMembers', ()), names)
        history, unbound = match_quota_members(window.get('historyMembers', ()), names)
        if missing or unbound:
            return False
        return (complete_history_proof(proof, required=True) or
                (required.issubset(proof.get('verifiedShareMembers', ())) and
                 history.issubset(proof.get('verifiedHistoryMembers', ()))))

    proofs = [p for p in proofs if current_members_and_shares(p)]
    if window.get('remainderHistory'):
        def covers_remainder(proof):
            names = proof.get('memberNames') or {}
            required, _ = history_bound_members(window, names)
            return bool(names) and (complete_history_proof(proof, required=True)
                                    or required.issubset(proof.get('verifiedHistoryMembers', ())))
        proofs = [p for p in proofs if covers_remainder(p)]
    if window.get('comparisonHistoryPeriod') and not window.get('requiredMethods'):
        proofs = [p for p in proofs if p.get('comparison', {}).get('previousAmounts')
                  and _covers_history(p['comparison'], window.get('comparisonHistoryWindow') or
                                      declared_months(window['comparisonHistoryPeriod'], window['comparisonHistoryPeriod']))]
    if window.get('memberShareInstructions'):
        proofs = [p for p in proofs if all(code in p.get('verifiedShareMembers', []) or p.get('checkedHistoryShares')
                  for code, name in p.get('memberNames', {}).items()
                  if any(name in clause for clause in window['memberShareInstructions']))]
    if allowed:
        proofs = [proof for proof in proofs if (window.get('requiredMethods') and complete_history_proof(proof, required=True))
                  or ((proof.get('method') == 'GUIDED' or window.get('compareQuotaChanges')) and (proof.get('comparison', {}).get('analysisRef'),
                       proof.get('comparison', {}).get('outputRef')) in allowed)]
    if not proofs:
        return False
    if window.get('requestedPlaces') is not None:
        proofs = [p for p in proofs if p.get('places', 2) == window['requestedPlaces']]
    if window.get('plans'):
        plans = window['plans']
        sole_history = sum(plan['method'] == 'HISTORY_SHARE' for plan in plans) == 1
        def satisfies(proof, plan):
            baseline = proof.get('comparison') or {}
            if (plan['method'] == 'HISTORY_SHARE' and sole_history and baseline.get('verifiedHistoricalBaseline')
                    and (baseline.get('analysisRef'), baseline.get('outputRef')) in allowed
                    and _covers_history(baseline, window)):
                return True
            return (proof.get('planId') == plan['id'] or len(plans) == 1 and not proof.get('planId')) and (
                proof.get('requestedMethod', proof.get('method')) == plan['method']
                and (plan['method'] != 'HISTORY_SHARE' or complete_history_proof(proof, required=True))
                and (plan['method'] != 'GUIDED' or not equal_months(window, plan['id']) or proof.get('checkedEqualMonths')))
        by_scope = {}
        for proof in proofs:
            identity = (tuple(sorted(stored_quota_scopes(proof, artifact).items())), proof.get('places', 2))
            by_scope.setdefault(('quota', identity), []).append(proof)
            if window.get('compareQuotaChanges') and (coords := stored_quota_coordinates(proof, artifact)):
                by_scope.setdefault(('coordinates', tuple(sorted(coords.items())), proof.get('places', 2)), []).append(proof)
        return any(all(any(satisfies(p, plan) for p in group) for plan in plans) for group in by_scope.values())
    if not window.get('requiredMethods'):
        return bool(proofs)
    # Only pair plans for the same source quotas, member set, and rounding precision.
    scopes = {}
    for proof in proofs:
        if not proof.get('annualScopes'):
            continue
        method = proof.get('requestedMethod') or ('HISTORY_SHARE' if proof.get('checkedHistoryShares') else proof.get('method'))
        if method == 'HISTORY_SHARE' and not complete_history_proof(proof, required=True):
            continue
        if method == 'GUIDED' and window.get('guidedEqual') and not proof.get('checkedEqualMonths'):
            continue
        key = (tuple(sorted(stored_quota_scopes(proof, artifact).items())), proof.get('places', 2))
        scopes.setdefault(key, set()).add(method)
    return any(set(window['requiredMethods']) <= methods for methods in scopes.values())


def plan_values(table, columns, members, *, coordinates=None):
    # The table can use business captions. Source quotas determine the member and year.
    coordinates = coordinates if coordinates is not None else table.get('allocationEvidence', {})
    names = coordinates.get('memberNames') or {}
    aliases = quota_member_aliases({member: names.get(member, member) for member in members})
    years = coordinates.get('quotaYears') or ()
    wide = columns.get('memberColumns')
    if wide is not None and (set(wide) != set(members) or len(set(wide.values())) != len(members)):
        raise AnalysisError('ALLOCATION_EVIDENCE', '宽表中的各分项列与已选年度分项需一一对应。')
    amounts = {}
    for row in table['rows']:
        values = row_values(row, table['columns'])
        label = values.get(columns['period'])
        period = period_code(label)
        if not period and len(years) == 1 and isinstance(label, str) and re.fullmatch(r'(?:0?[1-9]|1[0-2])月', label.strip()):
            period = period_code(f'{years[0]}年{label.strip()}')
        if not period or period[4] != 'Y':
            raise AnalysisError('ALLOCATION_EVIDENCE', '请提供有效的逐月时期。仅当所选额度的年度唯一时，月份可省略年份。',
                                {'period': label, 'quotaYears': list(years)})
        if years and period[:4] not in years:
            raise AnalysisError('ALLOCATION_EVIDENCE', '计划月份超出所选年度额度的时期。', {'period': period, 'quotaYears': list(years)})
        if wide is None:
            caption = values.get(columns['member'])
            matches = {caption} if isinstance(caption, str) and caption in members else aliases.get(''.join(str(caption).split()), set())
            if len(matches) != 1:
                raise AnalysisError('ALLOCATION_EVIDENCE', '计划中的分项未对应到唯一的已选额度。请使用该来源的分项编码或唯一名称。',
                                    {'member': caption, 'period': period, 'matchingCodes': sorted(matches)})
            items = [(next(iter(matches)), columns['amount'])]
        else:
            items = wide.items()
        for member, field in items:
            if (member, period) in amounts:
                raise AnalysisError('ALLOCATION_EVIDENCE', '同一分项和月份出现多次。请为每个业务坐标保留一个计划金额。',
                                    {'member': member, 'period': period})
            try:
                value = Decimal(str(values[field]))
                if not value.is_finite():
                    raise ValueError()
            except (KeyError, ValueError, ArithmeticError):
                raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} {period} 的计划金额无效。')
            amounts[member, period] = value
    return amounts


def compare_allocation(proof, table, prior, output_ref):
    delivered = report_values(prior) if prior.get('publicationState') == 'PUBLISHED' else prior.get('derivedValues', [])
    previous = next((v for v in delivered if v.get('derivedId') == output_ref), {})
    basis = previous.get('allocationEvidence') or {}
    if not complete_history_proof(basis) or not basis.get('annualScopes') or not comparable_scopes(proof, basis, prior):
        raise AnalysisError('ALLOCATION_BASELINE', '请选择同一年度、同一业务范围的已核验方案。比较调额前后时，在本轮登记 compareQuotaChanges。')
    if prior.get('publicationState') == 'PUBLISHED' and (document := prior.get('freeDocument')):
        from .allocation_display import verify_report_tables
        try:
            verify_report_tables({**prior, 'derivedValues':delivered}, document.get('html') or '')
        except AnalysisError as error:
            if error.code != 'ALLOCATION_DISPLAY_MISMATCH':
                raise
            raise AnalysisError('ALLOCATION_BASELINE', '历史版展示的月表与该版的核验金额有差异。请先修订历史版，再比较两版。',
                                {'analysisRef': prior['analysisRef'], 'discrepancy': error.details}) from error
    members = proof['annualScopes'].keys()
    current = plan_values(table, proof['columns'], members, coordinates=proof)
    old = plan_values(previous, basis['columns'], members)
    if current.keys() != old.keys():
        raise AnalysisError('ALLOCATION_BASELINE', '比较的两份方案必须逐分项覆盖相同的目标月份。')
    changes = {key: value - old[key] for key, value in current.items()}
    maximum = max(abs(change) for change in changes.values())
    return {'analysisRef': prior['analysisRef'], 'outputRef': output_ref, 'historyPeriod': basis['historyPeriod'],
            **{k: basis[k] for k in ('historyPeriods', 'periodScenarios', 'referencePeriods', 'calendarReceipts', 'nonnegativeMonths') if k in basis},
            'baselineOrigin': 'PUBLISHED' if prior.get('publicationState') == 'PUBLISHED' else 'RECONSTRUCTED',
            'verifiedHistoricalBaseline': (prior.get('publicationState') == 'PUBLISHED'
                and complete_history_proof(basis, required=True)
                and comparable_scopes(proof, basis, prior)),
            'positions': len(changes), 'maximumAbsoluteChange': str(maximum),
            'annualDifferences': {m: str(sum(v for (member, _), v in changes.items() if member == m)) for m in members},
            'previousAmounts': {member: {p: str(old[member, p]) for m, p in old if m == member}
                                for member in members},
            'largestChanges': [{'member': m, 'period': p, 'previous': str(old[m,p]), 'current': str(current[m,p]),
                                'difference': str(diff)} for (m,p), diff in sorted(changes.items()) if abs(diff) == maximum]}


def referenced_history_plan(service, basis, inputs):
    if not service.turn:
        return None
    changed = (service.turn.state.get('allocationHistory') or {}).get('compareQuotaChanges')
    if basis.get('method') != 'GUIDED' and not changed:
        return None
    selected = {row['ref']: row for row in inputs if row.get('ref') in basis['annualRefs']}
    if len(selected) != len(basis['annualRefs']):
        return None
    scopes, coordinates = {}, {}
    for row in selected.values():
        member = (row.get('dimensions') or {}).get(basis['memberDimension'])
        if not member or not row.get('bindingRef') or row.get('valueState') != 'PRESENT':
            return None
        scopes[member] = annual_scope(row)
        if changed:
            coordinates[member] = comparable_quota(row)
    return historical_baseline(service, scopes, service.turn.state.get('request', ''), coordinates=coordinates)


@allocation_decimal_context()
def comparison_for_delivery(table):
    """Project the two verified plans on the same fee and month axes, including stored plans."""
    proof = table.get('allocationEvidence') or {}
    comparison = proof.get('comparison') or {}
    previous = comparison.get('previousAmounts')
    result = {k: v for k, v in comparison.items() if k != 'previousAmounts'}
    if not previous:
        return result
    members = sorted(proof['annualScopes'])
    current = plan_values(table, proof['columns'], members)
    months = sorted({period for _, period in current})
    monthly = []
    for period in months:
        before = [Decimal(previous[member][period]) for member in members]
        after = [current[member, period] for member in members]
        changes = [new - old for old, new in zip(before, after)]
        monthly.append({'period': period, 'previous': str(sum(before)), 'current': str(sum(after)),
                        'difference': str(sum(changes)), 'memberDifferences': list(map(str, changes))})
    maximum = max(abs(Decimal(row['difference'])) for row in monthly)
    return {**result, 'memberOrder': members, 'monthlyChanges': monthly,
            'largestMonthlyChanges': [row['period'] for row in monthly if abs(Decimal(row['difference'])) == maximum]}


def _review_history_weights(member, quota, months, delivered, run, proof, used):
    """Show the denominator only when frozen actuals reproduce every delivered month."""
    basis = run.get('allocation') or {}
    periods = proof.get('historyPeriods') or ()
    scene = reference_scene(proof, basis.get('historyScenario'))
    if (not periods or not basis.get('memberDimension')
            or quota.get('ref') not in set(basis.get('annualRefs', ()))
            or any(rule.get('member') == member for rule in basis.get('rules', ()))):
        return None
    scope = history_coordinate(quota, proof.get('historyDimensions'))
    candidates = [row for row in run.get('inputRecords', ()) if row.get('ref') in used
                  and (row.get('dimensions') or {}).get('DATATIME') in periods and history_coordinate(row) == scope]
    combination = basis.get('historyCombination', 'POOLED')
    missing = basis.get('missingMonthWeight')
    try:
        selected = history_records(candidates, scene, used)
        kind, observed, _, _ = history_weights(member, quota, periods, selected, scene=scene)
        if kind not in SHARE_BASES:
            return None
        weights = month_weights(observed, months, missing, combination, basis.get('yearWeights'))
        expected = allocate_periods(quota['value'], weights, places=proof.get('places', 2), signed_weights=True)
    except (AnalysisError, ValueError, ArithmeticError):
        # Other guided methods and archives without the full slice have no share proof.
        return None
    if any(expected[p] != value for p, value in zip(months, delivered)):
        return None
    totals = {}
    for p, value in observed.items():
        if value is not None:
            year = p[:4]
            totals[year] = totals.get(year, Decimal(0)) + value
    first = months[0]
    return {'observedTotals': {year: format(total, 'f') for year, total in sorted(totals.items())},
            'missingMonthWeight': missing, 'combination': combination, 'yearWeights': basis.get('yearWeights'),
            'totalWeight': format(sum(weights.values()), 'f'), 'examplePeriod': first,
            'exampleWeight': format(weights[first], 'f'), 'exampleAmount': format(expected[first], 'f'),
            'matchedMonths': len(months)}


@allocation_decimal_context()
def annual_review_totals(table, artifact):
    """Compare the delivered calendar rows with the exact annual facts used by this plan."""
    proof = table['allocationEvidence']
    if not proof.get('annualScopes') or not proof.get('columns') or not table.get('columns') or not table.get('rows'):
        return []
    run = next((r for r in artifact.get('pythonRuns', ()) if r.get('runRef') == table.get('pythonRunRef')), {})
    used = set(table.get('inputRefs', ()))
    records = [*artifact.get('facts', ()), *run.get('inputRecords', ())]
    annual = [f for f in records if f.get('bindingRef') and f.get('valueState') == 'PRESENT'
              and f.get('value') is not None and re.fullmatch(r'\d{4}N\d{4}', (f.get('dimensions') or {}).get('DATATIME') or '')]
    if not annual:
        return []
    scopes = stored_quota_scopes(proof, {'facts': annual})
    by_scope = {}
    for fact in annual:
        try:
            by_scope[annual_scope(fact)] = fact
        except (InvalidOperation, ValueError):
            continue  # Other annual observations can carry non-numeric measures.
    amounts = plan_values(table, proof['columns'], scopes)
    result = []
    for member, scope in scopes.items():
        quota = by_scope.get(scope)
        if not quota:
            continue
        year = quota['dimensions']['DATATIME'][:4]
        from .allocation_calendar import target_periods
        periods = target_periods(proof, year)
        months = [amounts.get((member, p)) for p in periods]
        if None in months:
            continue
        total = sum(months)
        limit = Decimal(str(quota['value']))
        row = {'member': member, 'year': year, 'unit': quota_unit(quota), 'quota': format(limit, 'f'),
               'monthlyTotal': format(total, 'f'), 'difference': format(total - limit, 'f')}
        checked = _review_history_weights(member, quota, periods, months, run, proof, used)
        if checked:
            row['historyWeightCheck'] = checked
        result.append(row)
    return result


def allocation_review_evidence(table, artifact=None):
    proof = table.get('allocationEvidence') or {}
    evidence = {k: proof[k] for k in ('method', 'requestedMethod', 'annualMembers', 'memberNames', 'places',
                'historyPeriod', 'referencePeriods', 'nonnegativeMonths', 'monthlyPositions', 'historyPositions', 'fixedRuleMembers') if k in proof}
    if artifact and (totals := annual_review_totals(table, artifact)):
        evidence['annualTotals'] = totals
    if proof.get('comparison'):
        evidence['comparison'] = comparison_for_delivery(table)
    return evidence


_PREVIOUS_PLAN = re.compile(r'上一?版|前一版|上一(?:个|份|套)方案|刚才的方案|原方案')


def continues_allocation(request):
    return bool(re.search(r'分[摊配月解]|拆[到分解]|按月|每月|月度建议|月表', request)
                and re.search(r'差[别异额]|变动|对[比照]|比较|保留', request)
                and (_PREVIOUS_PLAN.search(request) or re.search(r'历史(?:版|方案)', request))
                and re.search(r'同一.{0,12}(?:额度|年度目标)|沿用.{0,12}额度|保留.{0,8}(?:版|方案)|'
                              r'(?:还是|仍用|仍按)[^。！？；]{0,60}(?:年度额度|年度目标)', request))


def delivered_plan_comparison(service, request, context):
    """Resolve a request to review existing monthly plans to their published operands."""
    compact = ''.join(request.split())
    if not (service and service.turn and re.search(r'比较|对照|对比|核对|修订|修正|复核', compact)
            and re.search(r'(?:已(?:经)?(?:算好|算完|核验|编好|编制|生成|交付|保存)|现有|原有|已有)的?(?:这|那)?(?:两|二|2)(?:份|个|套|张)?版?(?:月表|方案|分月表|分月方案)', compact)):
        return None
    if re.search(r'改按|改为|重新(?:编制|拆分|分摊|分配)|再(?:编|给|做|出)(?:一|个|新)|新增(?:方案|安排|规则)', compact):
        return None
    state = service.turn.state
    if context is not None and (not isinstance(context, dict) or context.get('mode') == 'NEW'):
        return None
    cited = re.findall(r'ana_[a-zA-Z0-9]+:\d+', compact)
    selected = (context or {}).get('contextRefs', state.get('selectedContextRefs', []))
    records = [r for r in state.get('businessContexts', []) if r.get('analysisRef')
               and (not selected or r.get('contextRef') in selected)]
    refs = set(cited) if cited else {r['analysisRef'] for r in (records if selected else records[-1:])}
    matches = []
    for ref in refs:
        try:
            artifact = service.store.get_analysis(service.owner, ref)
        except AnalysisError as error:
            if error.code == 'NOT_FOUND':
                continue
            raise
        if artifact.get('publicationState') != 'PUBLISHED':
            continue
        for table in report_values(artifact):
            proof = table.get('allocationEvidence') or {}
            comparison = proof.get('comparison') or {}
            if (proof.get('method') == 'GUIDED' and proof.get('annualScopes') and proof.get('historyPeriod')
                    and comparison.get('analysisRef') and comparison.get('outputRef') and comparison.get('previousAmounts')):
                matches.append({'analysisRef': ref, 'outputRef': table['derivedId'], 'historyPeriod': proof['historyPeriod'], 'historyWindow': frozen_history_window(proof),
                                'baseline': {k: comparison[k] for k in ('analysisRef', 'outputRef')}})
    return matches[0] if len(matches) == 1 else None


def history_plan_choices(service, request, *, quota_changes=False, selected_contexts=None, selected_scope=False):
    continuing = continues_allocation(request)
    if not (quota_changes or selected_scope or _compares_history(request) or continuing):
        return []
    contexts = service.turn.state.get('businessContexts', []) if service.turn else []
    cited = re.findall(r'ana_[a-zA-Z0-9]+:\d+', request)
    selected = selected_contexts
    if selected is None:
        selected = service.turn.state.get('selectedContextRefs', ()) if service.turn else ()
    if (quota_changes or selected_scope or continuing) and selected:
        contexts = [c for c in contexts if c.get('contextRef') in selected]
        if cited:
            cited = [ref for ref in cited if any(c.get('analysisRef') == ref for c in contexts)]
            if not cited:
                return []
    elif not cited and (selected_scope or _PREVIOUS_PLAN.search(request)):
        # A relative reference belongs to the preceding delivery, even if that delivery has no plan.
        contexts = [c for c in contexts if c.get('status') in ('DIRECT', 'READY', 'PARTIAL')][-1:]
    refs = dict.fromkeys(cited or [c['analysisRef'] for c in contexts if c.get('analysisRef') and c.get('status') == 'READY'])
    # Reusing the published amounts of a selected or preceding plan is a different
    # operation from certifying that its months follow strict historical weights.
    relative_sources = set(cited)
    if not relative_sources and continuing:
        delivered = [c for c in contexts if c.get('status') in ('READY', 'DIRECT', 'PARTIAL')]
        referenced = [c for c in delivered if c.get('contextRef') in selected] if selected else delivered[-1:]
        relative_sources.update(c.get('analysisRef') for c in referenced if c.get('analysisRef'))
    choices, guided_references = [], []
    for ref in reversed(refs):
        try:
            prior = service.store.get_analysis(service.owner, ref)
        except AnalysisError as error:
            if error.code == 'NOT_FOUND':
                continue
            raise
        if prior.get('publicationState') != 'PUBLISHED':
            continue
        for product in report_values(prior):
            proof = product.get('allocationEvidence') or {}
            if _historical_proposal(proof) or ((quota_changes or selected_scope) and proof.get('annualScopes')
                                               and proof.get('columns') and complete_history_proof(proof)):
                candidates = choices
            elif ref in relative_sources and _has_observed_monthly_basis(proof):
                candidates = guided_references
            else:
                continue
            normalized = {**proof, 'annualScopes': stored_quota_scopes(proof, prior)}
            if 'periodScenarios' not in proof:
                archived = next((r.get('allocation') for r in prior.get('pythonRuns', ()) if r.get('runRef') == product.get('pythonRunRef')), None)
                if archived and archived.get('historyScenario') and proof.get('historyPeriods'):
                    normalized['periodScenarios'] = dict.fromkeys(proof['historyPeriods'], allocation_scenario(archived['historyScenario']))
            if quota_changes:
                normalized['quotaCoordinates'] = stored_quota_coordinates(proof, prior)
            candidates.append((ref, {**product, 'allocationEvidence': normalized}))
    if guided_references:
        scoped_choices = [choice for choice in choices if choice[0] in relative_sources]
        return scoped_choices or guided_references
    return choices


def _has_observed_monthly_basis(proof):
    """A guided plan with an observed history for every member and month can be cited as delivered."""
    members = proof.get('annualScopes') or {}
    periods = proof.get('historyPeriods') or []
    return (proof.get('method') == 'GUIDED' and bool(proof.get('columns')) and bool(members) and bool(periods)
            and len(set(periods)) == len(periods) and not proof.get('fixedRuleMembers') and not proof.get('comparison')
            and proof.get('historyPositions') == len(members) * len(periods)
            and proof.get('monthlyPositions') == (sum(len(v) for v in proof['targetPeriods'].values())
                if 'targetPeriods' in proof else len(members) * 12))


def history_plan_reference(ref, product, prior=None):
    proof = product['allocationEvidence']
    baseline = {'analysisRef':ref, 'outputRef':product['derivedId']}
    monthly = {}
    if proof.get('columns') and product.get('rows') and len(proof['annualScopes']) <= 3:
        for (member, period), amount in sorted(plan_values(product, proof['columns'], proof['annualScopes']).items()):
            monthly.setdefault(member, {})[period] = str(amount)
    run = next((r for r in (prior or {}).get('pythonRuns', []) if r.get('runRef') == product.get('pythonRunRef')), {})
    basis = run.get('allocation') or {}
    guided = {}
    if basis.get('memberDimension') and ('periodScenarios' in proof or basis.get('historyScenario')):
        refs = set(basis.get('annualRefs', []))
        quotas = [r for r in run.get('inputRecords', []) if r.get('ref') in refs]
        coordinates = {(r['dimensions'].get('DATATIME'), r['dimensions'].get('MD_SCENE')) for r in quotas}
        if len(coordinates) == 1 and {r['dimensions'].get(basis['memberDimension']):annual_scope(r) for r in quotas} == stored_quota_scopes(proof, prior or {}):
            period, scene = coordinates.pop()
            guided = {'method':'GUIDED','annualPeriod':period,'annualScenario':scene,
                      'memberDimension':basis['memberDimension'],'members':list(proof['annualScopes']),
                      **({'historyScenario':basis['historyScenario']} if 'historyScenario' in basis else {}),'places':proof['places'],'baseline':baseline}
    return {'baseline': baseline, **({'guidedPlan':guided} if guided else {}),
            'members':proof.get('memberNames') or {m:m for m in proof['annualScopes']},
            'historyPeriod':proof['historyPeriod'], 'historyWindow': frozen_history_window(proof, basis), **({'previousAmounts':monthly} if monthly else {})}


def quota_member_aliases(names):
    aliases = {}
    for code, label in names.items():
        for value in (code, label):
            aliases.setdefault(''.join(str(value).split()), set()).add(code)
    return aliases


def match_quota_members(requested, names):
    """Resolve each declared member to one code in the selected business dimension."""
    aliases = quota_member_aliases(names)
    matched, missing = set(), []
    for name in requested:
        candidates = aliases.get(''.join(name.split()), set())
        if len(candidates) == 1:
            matched.update(candidates)
        else:
            missing.append(name)
    return matched, missing


def missing_quota_members(window, names):
    return match_quota_members(window.get('requestedMembers', ()), names)[1]


def require_quota_members(window, names):
    root = window.get('componentRoot')
    if root and match_quota_members([root], names)[0]:
        raise AnalysisError('ALLOCATION_EVIDENCE', '本轮按分项各自的年度额度编制。请采用表内直接分项的额度和月度实际，父项金额用于核对合计。',
                            {'requiredInput': 'ANNUAL_QUOTAS', 'componentRoot': root})
    requested = window.get('requestedMembers')
    if not requested:
        return
    matched, missing = match_quota_members(requested, names)
    if missing:
        raise AnalysisError('ALLOCATION_EVIDENCE', '需先取得用户点名科目各自的年度额度。',
                            {'requiredInput': 'ANNUAL_QUOTAS', 'memberNames': missing})
    if extra := names.keys() - matched:
        raise AnalysisError('ALLOCATION_EVIDENCE', '请单独选择本轮指定科目的年度额度，其他明细可用于解释。',
                            {'memberNames': requested, 'extraMembers': [names[k] for k in sorted(extra)]})


def history_bound_members(window, names):
    """Bind the historical instruction to member identities from the selected form."""
    shares = window.get('memberShareInstructions', ())
    exact, missing = match_quota_members(window.get('shareMembers', ()), names)
    if missing:
        raise AnalysisError('ALLOCATION_EVIDENCE', '按历史占比的分项须对应到本版选定的科目。', {'memberNames': missing})
    exact.update(code for code, name in names.items() if any(name in clause for clause in shares))
    history, missing = match_quota_members(window.get('historyMembers', ()), names)
    if missing:
        raise AnalysisError('ALLOCATION_EVIDENCE', '参考历史的分项须对应到本版选定的科目。', {'memberNames': missing})
    if not window.get('remainderHistory'):
        return history | exact, exact
    clauses = window.get('fixedScheduleInstructions', ())
    fixed = set()
    for code, name in names.items():
        # A settlement instruction may use the form label without the expense suffix.
        stem = re.sub(r'(?:费用|费)$', '', name)
        aliases = [name]
        if len(stem) >= 2 and sum(other.startswith(stem) for other in names.values()) == 1:
            aliases.append(stem)
        if any(alias in clause for alias in aliases for clause in clauses):
            fixed.add(code)
    remainder = set(names) - fixed
    if any(re.search(r'其余|其他|剩余', clause) for clause in shares):
        exact.update(remainder)
    return history | remainder | exact, exact


def allocation_method(window, specification):
    if plans := window.get('plans'):
        choices = [p for p in plans if specification.get('planId') == p['id'] or len(plans) == 1 and not specification.get('planId')]
        if len(choices) != 1 or specification.get('method', choices[0]['method']) != choices[0]['method']:
            raise AnalysisError('ALLOCATION_INTENT', '请绑定本轮已声明方案的 planId 和分摊方式。', {'plans': plans})
        return choices[0]['method']
    if window.get('requiredMethod') == 'HISTORY_SHARE':
        return 'HISTORY_SHARE'
    method = specification.get('method')
    if method is None and specification.get('rules'):
        return 'GUIDED'
    if method not in ('HISTORY_SHARE', 'GUIDED'):
        raise AnalysisError('ALLOCATION_INTENT', '请按本轮意图在分月计算中指定 method。分项的依据不同可用 GUIDED，并登记严格按历史占比的 shareMembers。',
                            {'field': 'method', 'requiresSourceQuery': False})
    return method


def equal_months(window, plan_id=None):
    plans = window.get('plans') or ()
    return bool(window.get('guidedEqual') or any(p.get('equalMonths') and
                (p['id'] == plan_id or len(plans) == 1 and not plan_id) for p in plans))


def declared_allocation_intent(question, intent, window, metric=None, prior_members=(), scope_labels=()):
    from .dimension_scopes import concept, scenario_name
    plans = intent.get('plans') or []
    compact = ''.join(question.split())
    if (not plans or len({p['id'] for p in plans}) != len(plans) or
            any(p['method'] not in ('HISTORY_SHARE', 'GUIDED') or ('userQuote' in p and (not p['userQuote'].strip() or ''.join(p['userQuote'].split()) not in compact)) for p in plans)):
        raise AnalysisError('ALLOCATION_INTENT', '每版方案须有独立标识、编制方式和对应的用户原话。')
    for name in (*intent.get('members', []), *intent.get('shareMembers', []), *intent.get('historyMembers', [])):
        if not name.strip() or (''.join(name.split()) not in compact and name not in prior_members):
            raise AnalysisError('ALLOCATION_INTENT', '用户点名的科目应保留原名，表内展开的分项由来源回执确认。')
    result = {**window, 'plans': plans}
    scope = intent.get('scope')
    members = list(dict.fromkeys(intent.get('members') or ()))
    if scope == 'SELECTED_MEMBERS' and not members:
        members = list(prior_members)
    quote = ''.join((intent.get('componentQuote') or '').split())
    # Business coordinates identify the amount. Quoting them together supplies no
    # instruction to switch from allocating that amount to allocating each child.
    instruction = quote
    labels = {''.join(label.split()) for label in (metric, *scope_labels) if isinstance(label, str) and label.strip()}
    for label in sorted(labels, key=lambda value: (-len(value), value)):
        instruction = instruction.replace(label, '')
    valid_quote = bool(quote and quote in compact and any(ch.isalnum() for ch in instruction))
    if scope == 'FORM_COMPONENTS' and members and metric and not valid_quote:
        parent_name = ''.join(metric.split())
        other_mentions = compact.replace(parent_name, '')
        unconfirmed = [name for name in members if (part := ''.join(name.split())) != parent_name
                       and part in parent_name and part not in other_mentions and name not in prior_members]
        if unconfirmed:
            raise AnalysisError('ALLOCATION_INTENT', '这些名称仅出现在所选科目的全称中。拆分该科目的年度额度可使用完整科目名；用户要求展开明细时，引用该要求并从表内构成确认分项。',
                                {'field': 'allocationIntent.members', 'metric': metric, 'unconfirmedMembers': unconfirmed,
                                 'nextTool': 'AnalysisTask', 'requiresSourceQuery': False})
    split = intent.get('componentQuotas', bool(window.get('componentQuotas')))
    if (valid_quote and 'componentQuotas' not in intent and not split
            and not any(name != metric for name in members)):
        raise AnalysisError('ALLOCATION_INTENT', '原话已登记。请按用户要求明确 componentQuotas：false 使用所选科目的年度总额及其月度历史，true 使用表内各分项自己的额度和历史。',
                            {'field': 'allocationIntent.componentQuotas', 'requiresSourceQuery': False, 'nextTool': 'AnalysisTask'})
    if scope == 'FORM_COMPONENTS' and split and metric:
        # The form root locates its children. It cannot also attest that the user selected them.
        root_name = ''.join(metric.split())
        members = [name for name in members if ''.join(name.split()) != root_name]
        for field in ('historyMembers', 'shareMembers'):
            if any(''.join(name.split()) == root_name for name in intent.get(field, ())):
                raise AnalysisError('ALLOCATION_INTENT', '父科目用于定位表内分项。整版参考各分项自己的历史时，在计划中登记方法并省略分项例外；只给个别分项指定依据时，登记用户点名的分项。',
                                    {'field': 'allocationIntent.' + field, 'componentRoot': metric,
                                     'nextTool': 'AnalysisTask', 'requiresSourceQuery': False})
    # A named business row already identifies a quota. Switching to its children's
    # individual quotas needs a separate instruction or an existing confirmed selection.
    declared_children = (scope == 'FORM_COMPONENTS' and metric and ''.join(metric.split()) not in compact
                         and not intent.get('members') and intent.get('componentQuotas') is True)
    if (quote and (quote not in compact or split and not valid_quote)) or (split and not (declared_children or window.get('componentQuotas') or members or valid_quote)):
        raise AnalysisError('ALLOCATION_INTENT', '按所选科目总额分月时，保留完整科目名并设置 componentQuotas=false。按表内各分项分别编制时，以 componentQuote 引用该要求。沿用已发布月表的分项可选择该月表的上下文。',
                            {'field': 'allocationIntent', 'requiresSourceQuery': False})
    result.pop('componentRoot', None)
    if scope == 'FORM_COMPONENTS':
        result.pop('requestedMembers', None)
        if split and metric:
            result['componentRoot'] = metric
    if split or 'componentQuotas' in intent:
        result['componentQuotas'] = split
    if intent.get('quotaYear') and 'referencePeriods' not in intent and intent['quotaYear'] not in compact and intent['quotaYear'] != window.get('quotaYear'):
        raise AnalysisError('ALLOCATION_INTENT', '年度额度年份必须来自本轮或已确认的编制条件。')
    if any(p.get('equalMonths') and p['method'] != 'GUIDED' for p in plans):
        raise AnalysisError('ALLOCATION_INTENT', '整版按月均摊时选择 GUIDED。')
    if len(plans) == 1 and plans[0]['method'] == 'HISTORY_SHARE':
        result['requiredMethod'] = 'HISTORY_SHARE'
    if len(plans) > 1:
        result['requiredMethods'] = list(dict.fromkeys(p['method'] for p in plans))
    if 'nonnegativeMonths' in intent:
        result['nonnegativeMonths'] = intent['nonnegativeMonths']
    if 'annualScenario' in intent:
        scene = allocation_scenario(intent['annualScenario'])
        if scene != 'BUDGET' and scene in set(window.get('periodScenarios', {}).values()):
            quota_quote = ''.join((intent.get('annualSourceText') or '').split())
            source_labels = [scenario_name(intent['annualScenario']), intent['annualScenario']]
            reference_quotes = [''.join((s.get('periodText') or '').split()) for s in intent.get('referencePeriods', ())]
            year = str(intent.get('quotaYear') or '')
            if not quota_quote and year:
                # Accept an already explicit year/scenario clause. A separate
                # reference year's forecast alone cannot change the quota.
                candidates = [clause for clause in re.split(r'[，,。；;！？!?\n]', compact)
                              if set(re.findall(r'(?<!\d)\d{4}(?=年)', clause)) == {year}
                              and any(year + '年' + particle + label in clause for particle in ('','的')
                                      for label in source_labels)]
                if len(candidates) == 1:
                    quota_quote = candidates[0]
            if (not quota_quote or quota_quote not in compact or not any(label in quota_quote for label in source_labels)
                    or any(quota_quote in ref for ref in reference_quotes)):
                raise AnalysisError('ALLOCATION_INTENT', '参考期的情景已经登记。编制年度使用预算额度时省略 annualScenario；另选额度情景时，在 annualSourceText 引用单独指定该额度的原话。',
                                    {'field':'annualScenario', 'nextTool':'AnalysisTask', 'requiresSourceQuery':False})
        result['annualScenario'] = scene
    for key in ('quotaYear', 'compareQuotaChanges'):
        if key in intent:
            result[key] = intent[key]
    if 'historyDimensions' in intent:
        overrides = {}
        for key, value in intent['historyDimensions'].items():
            if concept(key) == '情景':
                if any(scene != allocation_scenario(value) for scene in window.get('periodScenarios', {}).values()) or ('periodScenarios' not in window and scenario_name(value) != '实际'):
                    raise AnalysisError('ALLOCATION_INTENT', '参考情景填在 referencePeriods 的各个期间中。沿用单情景声明时可填写 historyScenario。historyDimensions 只列调换的版本等维度。')
                # The historical actuals reader already checks this on each receipt.
                continue
            overrides[key] = value
        result['historyDimensions'] = overrides
    if members:
        result['requestedMembers'] = members
    elif (metric and metric in question and not result.get('componentQuotas') and not result.get('requestedMembers')
          and intent.get('scope') != 'SELECTED_MEMBERS'):
        result['requestedMembers'] = [metric]
    for key in ('shareMembers', 'historyMembers'):
        if intent.get(key):
            result[key] = list(dict.fromkeys(intent[key]))
    return result


def reference_window(segments, question, receipts=None):
    from .allocation_calendar import calendar_request, month_caption, resolved
    months, captions, fallback = {}, [], {}
    for segment in segments:
        quote = segment.get('periodText')
        if quote and ''.join(quote.split()) not in ''.join(question.split()):
            raise AnalysisError('ALLOCATION_PERIOD', '已填写的时期原文须来自本轮问题。')
        scene = allocation_scenario(segment['scenario'])
        codes = resolved(calendar_request(segment), receipts)['periodCodes']
        if 'emptyForecastBasis' in segment:
            quote_basis = ''.join(segment['emptyForecastBasis'].split())
            if (scene != 'FORECAST' or not quote_basis or quote_basis not in ''.join(question.split())):
                raise AnalysisError('ALLOCATION_PERIOD', '预计余额只能用于已指定的预计参考期间，请保留授权使用全年预计余额的原话。')
            fallback.update(dict.fromkeys(codes, segment['emptyForecastBasis']))
        for period in codes:
            if period in months and months[period] != scene:
                raise AnalysisError('ALLOCATION_PERIOD', f'{period} 有两种参考情景，请明确该月采用哪一种。')
            months[period] = scene
        captions.append(quote or month_caption(codes))
    result = {'periods': sorted(months), 'periodScenarios': months, 'quote': '、'.join(dict.fromkeys(captions)),
              'referencePeriods': segments}
    if fallback:
        result['forecastBalancePeriods'] = fallback
    if receipts is not None:
        result['calendarReceipts'] = receipts
    return result


SHARE_BASES = {'ACTUAL_SHARES', 'SOURCE_SHARES'}


def scene_at(scene, period):
    return scene.get(period) if isinstance(scene, dict) else scene


def reference_scene(window, fallback=None):
    return window.get('periodScenarios', fallback or 'ACTUAL')


def plan_for_reference(plan, caption, *, structured):
    spec = dict(plan)
    spec.pop('historyPeriod', None)
    if caption:
        spec['historyPeriod'] = caption
    if structured:
        spec.pop('historyScenario', None)
    return spec


def nonnegative_months(window, plan_id):
    plans = window.get('plans') or []
    return bool(window.get('nonnegativeMonths') or any(p.get('nonnegativeMonths') and (
        p['id'] == plan_id or plan_id is None and len(plans) == 1) for p in plans))


def plan_reference_scene(window, spec):
    if window['periods'] and 'periodScenarios' not in window and not spec.get('historyScenario'):
        raise AnalysisError('ALLOCATION_EVIDENCE', '请为参考期间登记情景，或为这一组历史数据指定 historyScenario。')
    return reference_scene(window, spec.get('historyScenario'))


def task_allocation_window(question, declared, existing, inherited, share_quote=None, intent=None, metric=None,
                           prior_members=(), scope_labels=(), calendar_receipts=None):
    structured = intent is not None and 'referencePeriods' in intent
    window = None
    if structured:
        window = reference_window(intent['referencePeriods'], question, calendar_receipts)
    elif declared is not None:
        if isinstance(declared, str) and ''.join(declared.split()) in ''.join(question.split()):
            # A quoted source label may include the actual-value caption after the dates.
            declared = re.sub(r'(?:的\s*)?(?:(?:逐月|月度|各月)\s*)?实际(?:数|值|支出|发生额)?\s*$', '', declared).rstrip()
        try:
            window = declared_months(declared, question)
        except AnalysisError:
            # Only an already delivered plan may supply a window omitted from the follow-up.
            if not inherited or declared_months(declared, '、'.join(declared) if isinstance(declared, list) else declared)['periods'] != inherited['periods']:
                raise
            window = inherited
    requested = None if structured else requested_allocation_history(question)
    if requested and window and requested['periods'] != window['periods']:
        raise AnalysisError('ALLOCATION_PERIOD', '本轮明确指定了分月依据的实际期间。历史方案的期间用于对照该方案。',
                            {'historyPeriod': requested['quote'], 'periods': requested['periods']})
    window = window or requested or existing or inherited
    if not window:
        if not intent:
            return None
        window = reference_window([], question)
    if not window['periods'] and intent and (any(p['method'] == 'HISTORY_SHARE' for p in intent.get('plans', ())) or intent.get('shareMembers') or intent.get('historyMembers')):
        raise AnalysisError('ALLOCATION_PERIOD', '按历史编制须登记参考期间和情景。')
    if intent is None and existing and existing.get('plans'):
        return existing
    window = {k:v for k,v in window.items() if k != 'requestedPlaces'}
    places = requested_allocation_places(question)
    if places is None:
        places = (existing or {}).get('requestedPlaces', (inherited or {}).get('requestedPlaces'))
    if places is not None:
        window['requestedPlaces'] = places
    compact = ''.join(question.split())
    clauses = [p for p in re.split(r'[，,。；;！？!?\n]|(?=另一版|第二版)', compact) if p]
    component_quota = r'(?:各(?:个|项)?|每(?:个|项))(?:费用)?(?:分项|明细(?:项目)?|科目|项目|费用)(?:各自)?的?(?:年度|全年)(?:额度|预算|目标)'
    if any(not re.search(r'不(?:用|必|查|取|需)|无需|估算|测算|倒推|推算', part[:marker.start()])
           for part in clauses if (marker := re.search(component_quota, part))):
        window = {**window, 'componentQuotas': True}
    elif window.get('componentQuotas'):
        window = {k:v for k,v in window.items() if k != 'componentQuotas'}
    # Resolve the budget year separately from the dated observations used as weights.
    quota_years = set(re.findall(r'(?<!\d)((?:19|20)\d{2})年(?:的)?(?:月度|年度|全年|各分项)?(?:预算|额度|目标)', compact))
    if not quota_years:
        dates = set(re.findall(r'(?<!\d)((?:19|20)\d{2})年', compact))
        historical = {p[:4] for p in window['periods']}
        quota_years = dates - historical if re.search(r'年度额度|年预算|月度预算', compact) else set()
    if len(quota_years) == 1:
        window = {**window, 'quotaYear': next(iter(quota_years))}
    if intent is not None:
        existing = existing or {}
        if existing.get('nonnegativeMonths') and 'nonnegativeMonths' not in intent:
            window = {**window, 'nonnegativeMonths': True}
        prior_restricted = {p['id'] for p in existing.get('plans', []) if p.get('nonnegativeMonths')}
        if prior_restricted and intent.get('plans'):
            intent = {**intent, 'plans': [({'nonnegativeMonths': True, **p} if p['id'] in prior_restricted else p)
                                         for p in intent['plans']]}
        clean = {k: v for k, v in window.items() if k not in ('requiredMethod', 'requiredMethods', 'plans',
                 'guidedEqual', 'memberShareInstructions', 'fixedScheduleInstructions', 'remainderHistory', 'shareMembers', 'historyMembers')}
        return declared_allocation_intent(question, intent, clean, metric, prior_members, scope_labels)
    # Only a list explicitly defined as the membership of this plan fixes its requested rows.
    # Lists of exceptions and alternative business rules remain local to their own clauses.
    stated = re.search(r'(?:个分项|个项目|个科目|项费用|项|个费用项目)(?:分别是|分别为|包括|包含)([^。；;！？!?\n]+)', question)
    if stated:
        raw_names = re.split(r'[，,]\s*(?=请|并|再|各自|其中|结合|依据|按照|给|把|分别按)', stated[1], maxsplit=1)[0]
        members = [part.strip().strip('“”《》') for part in re.split(r'[、，,]|以及|和', raw_names)]
        if len(members) >= 2 and all(members):
            window = {**window, 'requestedMembers': list(dict.fromkeys(members))}
    if share_quote is not None and (not share_quote.strip() or ''.join(share_quote.split()) not in compact):
        raise AnalysisError('ALLOCATION_PERIOD', 'historyShareQuote 请引用本轮原话。')
    # A quotation identifies the evidence. The chosen method and its scope come from
    # the plan declaration or the calculation itself, including for older clients.
    if existing and existing.get('periods') == window['periods']:
        return {**existing, **window}
    return window


def historical_baseline(service, scopes, request, *, coordinates=None, exclude_analysis=None):
    """Select a published plan under the same business coordinates and the requested quota policy."""
    expected = {'annualScopes': scopes, 'quotaCoordinates': coordinates, 'compareQuotaChanges': bool(coordinates)}
    state = service.turn.state if service.turn else {}
    pinned = {(p['analysisRef'], p['outputRef']) for p in state.get('allocationBaselines', ())}
    available = history_plan_choices(service, request, quota_changes=bool(coordinates), selected_scope=bool(pinned))
    if pinned:
        available = [(ref, product) for ref, product in available if (ref, product.get('derivedId')) in pinned]
    previous = previous_allocation_window(state)
    if previous:
        available = [(ref, product) for ref, product in available
                     if _covers_history(product['allocationEvidence'], previous)]
    if previous and not any(comparable_scopes(expected, product['allocationEvidence'], {}) for _, product in available):
        for ref in dict.fromkeys(state.get('buildRefs', ())):
            try:
                artifact = service.store.get_analysis(service.owner, ref)
            except AnalysisError as error:
                if error.code != 'NOT_FOUND':
                    raise
                continue
            for product in report_values(artifact):
                proof = product.get('allocationEvidence') or {}
                if (_historical_proposal(proof) and _covers_history(proof, previous)
                        and comparable_scopes(expected, proof, artifact)):
                    available.append((ref, {**product, 'allocationEvidence':{**proof, 'annualScopes':stored_quota_scopes(proof, artifact),
                                                                                 'quotaCoordinates':stored_quota_coordinates(proof, artifact)}}))
    choices = {}
    for ref, product in available:
        proof = product['allocationEvidence']
        if ref != exclude_analysis and comparable_scopes(expected, proof, {}):
            values = plan_values(product, proof['columns'], scopes)
            choices.setdefault(tuple(sorted(values.items())), {'analysisRef':ref,'outputRef':product['derivedId']})
    if len(choices) > 1:
        raise AnalysisError('ALLOCATION_BASELINE', '本会话已交付多个同口径历史方案，选择用于对比的 baseline。',
                            {'choices': list(choices.values())})
    if not choices and available and re.search(r'(?:同一|相同|沿用|保持|原有).{0,16}(?:额度|年度目标)', request):
        raise AnalysisError('ALLOCATION_BASELINE', '本轮要求沿用上版额度，请按历史版逐个费用成员绑定年度额度。合计行只能支撑合计的分月计划。',
                            {'currentMembers':list(scopes), 'historyPlans':[history_plan_reference(r,v) for r,v in available]})
    return next(iter(choices.values()), None)


def report_comparison_view(service, artifact, *, selected=None):
    """Resolve comparison amounts for the report without altering frozen calculation outputs."""
    products = list(report_values(artifact, selected))
    if artifact.get('partialReason'):
        return {**artifact, 'derivedValues': products}, {}
    frozen = (artifact.get('completionContext') or {}).get('userRequest') or ''
    request = service.turn.state.get('request') if service.turn else None
    pinned = (artifact.get('freeDocument') or {}).get('allocationBaselines') or {}
    references = {}
    for index, table in enumerate(products):
        proof = table.get('allocationEvidence') or {}
        changed = proof.get('compareQuotaChanges')
        if (proof.get('method') != 'GUIDED' and not changed) or not proof.get('annualScopes'):
            continue
        proof = {**proof, 'annualScopes': stored_quota_scopes(proof, artifact)}
        coordinates = stored_quota_coordinates(proof, artifact) if changed else None
        output = table['derivedId']
        previous = proof.get('comparison') or {}
        search_options = {'coordinates': coordinates, 'exclude_analysis': artifact.get('analysisRef')}
        baseline = previous or pinned.get(output) or historical_baseline(service, proof['annualScopes'], request or '', **search_options)
        if not baseline and frozen and frozen != request:
            baseline = historical_baseline(service, proof['annualScopes'], frozen, **search_options)
        if baseline:
            references[output] = {key: baseline[key] for key in ('analysisRef', 'outputRef')}
            if not previous.get('previousAmounts') or 'verifiedHistoricalBaseline' not in previous:
                prior = service.store.get_analysis(service.owner, baseline['analysisRef'])
                comparison = compare_allocation(proof, table, prior, baseline['outputRef'])
                products[index] = {**table, 'allocationEvidence': {**proof, 'comparison': comparison}}
    return {**artifact, 'derivedValues': products}, references


def history_coordinate(fact, overrides=None):
    dimensions = {**(fact.get('dimensions') or {}), **(overrides or {})}
    return (fact.get('bindingRef'), fact.get('sourceMeasureCode') or fact.get('measureCode'),
            {k: v for k, v in dimensions.items() if k not in ('DATATIME', 'MD_SCENE')})


def _historical_proposal(proof):
    # A requested history-share plan may contain disclosed suggestions for verified empty histories.
    return (proof.get('requestedMethod', proof.get('method')) == 'HISTORY_SHARE'
            and bool(proof.get('annualScopes')) and complete_history_proof(proof, required=True))


def complete_history_proof(proof, *, required=False):
    if proof.get('checkedHistoryShares'):
        members = set(proof.get('annualScopes') or {})
        basis = proof.get('historyBasis') or {}
        return (bool(members) and set(basis) == members
                and set(basis.values()) <= SHARE_BASES | {'ALL_ZERO', 'NO_DATA', 'ZERO_OR_EMPTY'}
                and proof.get('historyPositions') == len(members) * proof.get('historyMonthCount', 0)
                and proof.get('historyMonthCount', 0) > 0)
    if proof.get('method') != 'HISTORY_SHARE':
        return not required
    count = len(proof.get('annualScopes') or {})
    return count > 0 and not proof.get('fixedRuleMembers') and proof.get('historyPositions') == 12 * count


def weight_multiplier(fact, quota):
    """Weights share a base unit. Keep the quota and published amounts in the quota's unit."""
    try:
        label, factor = base_unit(fact, quota)
        target, _ = base_unit(quota, fact)
    except ValueError as exc:
        raise AnalysisError('ALLOCATION_EVIDENCE', str(exc)) from exc
    if label != target:
        raise AnalysisError('ALLOCATION_EVIDENCE', f'历史单位 {label!r} 与额度单位 {target!r} 无可核实的换算关系。')
    return factor


def estimate_notes(proof):
    reasons = {'ALL_ZERO': '各月实际发生额均为零', 'NO_DATA': '所查各月均未返回实际金额',
               'ZERO_OR_EMPTY': '有记录的月份实际发生额均为零，其余月份未返回实际金额'}
    if any(allocation_scenario(s) != 'ACTUAL' for s in proof.get('periodScenarios', {}).values()):
        reasons = {'ALL_ZERO': '各月来源金额均为零', 'NO_DATA': '所查各月均未返回金额',
                   'ZERO_OR_EMPTY': '有记录的月份金额均为零，其余月份未返回金额'}
    names = proof.get('memberNames') or {}
    groups = {}
    for member, kind in (proof.get('historyBasis') or {}).items():
        if kind in reasons:
            equal = member in proof.get('equalEstimateMembers', ())
            groups.setdefault((kind, equal), []).append(names.get(member, member))
    return [f"{'、'.join(members)}在{proof['historyPeriod']}{reasons[kind]}。"
            + ('本版按月均摊，尾差按编制精度处理。' if equal else '') + '这部分月度金额为 AI 建议数，供业务部门选用。'
            for (kind, equal), members in groups.items()]


def history_weights(member, quota, periods, records, empty_reads=(), scene='ACTUAL', history_dims=None):
    """Return weights only after every requested month has an application receipt."""
    matched = {}
    for fact in records:
        period = fact['dimensions']['DATATIME']
        if period not in periods or not matches_scenario(fact, scene_at(scene, period)):
            raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 在 {period} 的回执情景与指定来源不一致。')
        if period in matched and matched[period]['ref'] != fact['ref']:
            raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 在 {period} 有多份历史来源，请确认口径。')
        if fact.get('valueState') not in ('PRESENT', 'NULL', 'NO_VALUE', 'NO_DATA'):
            raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 在 {period} 的历史金额尚未成功读取。', {'requiresSourceQuery': True})
        if (fact['valueState'] == 'PRESENT') != (fact.get('value') is not None):
            raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 在 {period} 的历史回执状态与返回值不一致。', {'requiresSourceQuery': True})
        matched[period] = fact
    empty = {}
    for read in empty_reads:
        if (read['bindingRef'], read['measureCode'], read['dimensions']) == history_coordinate(quota, history_dims):
            for period in read['periods']:
                if period in periods and allocation_scenario(read['scene']) == allocation_scenario(scene_at(scene, period)):
                    empty[period] = read['sourceRef']
    if any(matched[p]['valueState'] == 'PRESENT' for p in matched.keys() & empty.keys()):
        raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 的同月同情景同时有金额和空回执，请确认来源。')
    missing = [p for p in periods if p not in matched and p not in empty]
    if missing:
        raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 的历史占比缺少历史月份的成功取数回执：' + '、'.join(missing),
                            {'missingPeriods': missing, 'requiresSourceQuery': True})
    present = {p: Decimal(str(f['value'])) * weight_multiplier(f, quota) for p, f in matched.items()
               if f['valueState'] == 'PRESENT'}
    if any(not v.is_finite() for v in present.values()):
        raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 的历史金额含无效值，请核对来源金额。')
    if any(present.values()):
        basis = 'ACTUAL_SHARES' if all(actual_scene(scene_at(scene, p), [matched[p]] if p in matched else []) for p in periods) else 'SOURCE_SHARES'
    elif not present:
        basis = 'NO_DATA'
    else:
        basis = 'ALL_ZERO' if len(present) == len(periods) else 'ZERO_OR_EMPTY'
    # An explicitly empty month contributes no weight. Its source value stays empty.
    return basis, {p: present.get(p) for p in periods}, matched, {p:r for p,r in empty.items() if p not in matched}


def reference_forecast_balances(window, quota, inputs, matched, empty):
    """Resolve authorized empty forecast months without changing their original receipts."""
    from .budget_allocation import base_unit, remaining_forecast
    balances = {}
    for period in window.get('forecastBalancePeriods', {}):
        observed = matched.get(period)
        if observed and observed.get('valueState') == 'PRESENT':
            continue
        if not observed and period not in empty:
            raise AnalysisError('ALLOCATION_EVIDENCE', f'{period} 的月度预计尚未取得回执。')
        year = period[:4]
        months = [year + f'Y{m:04d}' for m in range(1, 13)]
        scenes = window['periodScenarios']
        actual_months = [p for p in months if allocation_scenario(scenes.get(p, '')) == 'ACTUAL']
        if not actual_months or actual_months != months[:len(actual_months)]:
            raise AnalysisError('ALLOCATION_EVIDENCE', '按全年预计余额确定单月预计需要明确的连续结账范围。')
        target = history_coordinate(quota, window.get('historyDimensions'))
        annual = [r for r in inputs if r.get('dimensions', {}).get('DATATIME') == year + 'N0001'
                  and matches_scenario(r, 'FORECAST') and history_coordinate(r) == target]
        with_rule = [r['ref'] for r in annual if (r.get('periodAggregation') or {}).get('ruleSource')]
        annual = distinct_observations(annual, with_rule)
        if len(annual) != 1:
            raise AnalysisError('ALLOCATION_EVIDENCE', '请选择同一科目、机构和版本的全年预计，连同各月历史一起参与编制。',
                                {'requiredInput':'ANNUAL_FORECAST', 'period':year, 'requiresSourceQuery':not annual})
        prior = [matched[p] for p in actual_months if p in matched]
        forecasts = [matched[p] for p in months[len(actual_months):] if p in matched and matches_scenario(matched[p], 'FORECAST')]
        try:
            result = remaining_forecast(annual[0], prior, actual_scenario=prior[0]['dimensions']['MD_SCENE'] if prior else 'ACTUAL',
                                        target_period=period, as_of_period=actual_months[-1], monthly_forecasts=forecasts)
            unit, scale = base_unit(annual[0], quota)
        except (ValueError, ArithmeticError) as exc:
            raise AnalysisError('ALLOCATION_EVIDENCE', str(exc), {'requiredInput':'FORECAST_BALANCE', 'period':period}) from exc
        balances[period] = {'method':result['method'], 'inputRefs':result['inputRefs'],
                            'emptyRef':observed['ref'] if observed else empty[period],
                            'weight':str(result['value'] * weight_multiplier(annual[0], quota)),
                            'baseValue':str(result['value'] * scale), 'unit':unit}
    return balances


def same_budget_observation(batch, cell):
    """Recognize a selected batch value and its form cell in the same frozen budget read."""
    from .models import decimal_value
    context = batch.get('context') or {}
    if (not all(context.get(k) for k in ('sourceId', 'snapshotId', 'contextId'))
            or context != cell.get('context') or not batch.get('bindingRef') or batch['bindingRef'] != cell.get('bindingRef')
            or not batch.get('sourceMeasureCode') or batch['sourceMeasureCode'] != (cell.get('sourceMeasureCode') or cell.get('measureCode'))
            or batch.get('dimensions') != cell.get('dimensions') or (batch.get('modelCode') and batch['modelCode'] != cell.get('modelCode'))
            or batch.get('valueState') != cell.get('valueState')):
        return False
    same_unit = (batch.get('unit'), batch.get('scale')) == (cell.get('unit'), cell.get('scale'))
    base_yuan = (batch.get('unit') == '元' and batch.get('scale') in ('1', 1) and cell.get('unit') in (None, '')
                 and cell.get('scale') in (None, '1', 1) and bool(batch['dimensions'].get('MD_CURRENCY')))
    if not (same_unit or base_yuan):
        return False
    if batch.get('valueState') == 'PRESENT':
        return (batch.get('value') is not None and cell.get('value') is not None
                and decimal_value(batch['value']) == decimal_value(cell['value']))
    return (batch.get('valueState') in ('NO_DATA', 'NULL', 'NO_VALUE')
            and batch.get('value') is None and cell.get('value') is None)


def distinct_observations(facts, preferred_refs=()):
    """Keep one reference for a batch row and its verified form cell, in either order."""
    by_coordinate = {}
    for fact in facts:
        key = (fact.get('bindingRef'), fact.get('sourceMeasureCode') or fact.get('measureCode'),
               tuple(sorted((fact.get('dimensions') or {}).items())))
        by_coordinate.setdefault(key, {})[fact['ref']] = fact
    result = []
    for references in by_coordinate.values():
        rows = list(references.values())
        if len(rows) == 2:
            batch = next((r for r in rows if r.get('batchId')), None)
            cell = next((r for r in rows if r.get('observationId') and r.get('cellKey')), None)
            if batch and cell and batch is not cell and same_budget_observation(batch, cell):
                result.append(cell if cell['ref'] in preferred_refs and batch['ref'] not in preferred_refs else batch)
                continue
        result.extend(rows)
    return result


def allocation_scenario(value):
    """Use the source code for standard budget scenarios, preserving custom scenario identifiers."""
    from .dimension_scopes import scenario_name
    return {'预算': 'BUDGET', '实际': 'ACTUAL', '预计': 'FORECAST'}.get(scenario_name(value), value)


def matches_scenario(row, expected):
    code = (row.get('dimensions') or {}).get('MD_SCENE')
    if not code:
        return False
    target = allocation_scenario(expected)
    source = allocation_scenario(code)
    if source == target:
        return True
    standard = ('BUDGET', 'ACTUAL', 'FORECAST')
    if source in standard and target in standard:
        return False
    caption = (row.get('dimensionNames') or {}).get('MD_SCENE')
    return bool(caption) and allocation_scenario(caption) == target


def resolve_allocation_scenario(value, rows):
    codes = {(row.get('dimensions') or {}).get('MD_SCENE') for row in rows}
    if value in codes:
        return value
    matched = {row['dimensions']['MD_SCENE'] for row in rows if matches_scenario(row, value)}
    if len(matched) > 1:
        raise AnalysisError('AMBIGUOUS_TABLE_MEMBER', '该情景名称对应多个来源编码，请按来源选择。',
                            {'dimension': 'MD_SCENE', 'member': value, 'codes': sorted(matched)})
    return next(iter(matched), value)


def history_records(candidates, scene, preferred_refs=(), *, allow_empty=False):
    if isinstance(scene, dict):
        selected = []
        for target in dict.fromkeys(scene.values()):
            subset = [row for row in candidates if scene.get(row['dimensions']['DATATIME']) == target]
            selected.extend(history_records(subset, target, preferred_refs, allow_empty=True))
        return selected
    try:
        code = resolve_allocation_scenario(scene, candidates)
        return distinct_observations(select_facts(candidates, {'MD_SCENE': code}, []), preferred_refs)
    except AnalysisError as error:
        if error.code == 'UNKNOWN_FILTER_MEMBER' and (allow_empty or not candidates or allocation_scenario(scene) in ('ACTUAL', 'FORECAST', 'BUDGET')):
            return []
        raise


def actual_scene(scene, records):
    return scene in ('ACTUAL', '实际', '实际数', '实际值') or bool(records) and all(
        (r.get('dimensionNames') or {}).get('MD_SCENE') in ('实际', '实际数', '实际值') for r in records)


def month_weights(history, target, missing_weight, combination='POOLED', year_weights=None):
    try:
        return historical_month_weights(history, target, missing_weight, combination, year_weights)
    except ValueError as exc:
        raise AnalysisError('ALLOCATION_EVIDENCE', str(exc)) from exc


def verify_detail_tables(outputs, plan, dimension, annual, entered):
    """A transposed detail table showing this plan's totals needs the same source members."""
    periods = sorted({p for _, p in entered})
    names = annual_member_names(annual.values(), dimension)
    totals = tuple(sum(entered[m, p] for m in annual) for p in periods)
    member_values = {m: tuple(entered[m, p] for p in periods) for m in annual}
    for table in outputs:
        if table is plan or table.get('outputKind') != 'TABLE' or table.get('pythonRunRef') != plan.get('pythonRunRef'):
            continue
        columns = table['columns']
        months = {int(match[1]): c['name'] for c in columns if (match := re.fullmatch(
            r'\s*(?:' + periods[0][:4] + r'\s*年\s*)?(0?[1-9]|1[0-2])\s*月\s*', c.get('label') or ''))}
        labels = [c['name'] for c in columns if c.get('type') == 'STRING']
        expected_months = [int(p[5:]) for p in periods]
        if set(months) != set(expected_months) or len(labels) != 1:
            continue
        rows = []
        for row in table['rows']:
            values = row_values(row, columns)
            try:
                amounts = tuple(Decimal(str(values[months[i]])) for i in expected_months)
            except (KeyError, ArithmeticError, ValueError):
                break
            rows.append((values.get(labels[0]), amounts))
        else:
            # Recognize the table by its actual monthly total and constituent rows.
            # An unrelated historic, comparison or partial table can have the same month headings.
            total_rows = [i for i, (_, amounts) in enumerate(rows) if amounts == totals]
            if len(total_rows) != 1 or len(rows) < 3:
                continue
            detail = [row for i, row in enumerate(rows) if i != total_rows[0]]
            if tuple(map(sum, zip(*(amounts for _, amounts in detail)))) != totals:
                continue
            available = set(annual)
            for label, amounts in detail:
                matches = [m for m in available if label in (m, names.get(m), (annual[m].get('dimensionNames') or {}).get(dimension))
                           and member_values[m] == amounts]
                if len(matches) != 1:
                    raise AnalysisError('ALLOCATION_EVIDENCE', f'分月明细“{label}”与已核验的分项范围或逐月金额不一致。请按该表各分项取得年度额度及历史依据，直接核验分项计划。')
                available.remove(matches[0])
            if available:
                raise AnalysisError('ALLOCATION_EVIDENCE', '分月明细遗漏已核验的年度分项，请核对完整计划。')


@allocation_decimal_context()
def verify_allocation(basis, window, inputs, outputs):
    from .allocation_calendar import target_periods
    def fail(message):
        raise AnalysisError('ALLOCATION_EVIDENCE', message)
    dimension = basis['memberDimension']
    scene = plan_reference_scene(window, basis)
    places = basis.get('places', 2)
    if type(places) is not int or not 0 <= places <= 16:
        fail('分摊金额精度应为 0 到 16 的整数。')
    periods = window['periods']
    by_ref = {row['ref']: row for row in inputs if row.get('ref')}
    annual = {}
    for ref in basis['annualRefs']:
        fact = by_ref.get(ref, {})
        dims = fact.get('dimensions') or {}
        code = period_code(dims.get('DATATIME'))
        member = dims.get(dimension)
        if not member or not code or code[4] != 'N' or fact.get('valueState') != 'PRESENT' or not fact.get('bindingRef'):
            fail('年度额度应引用已取得的年度分项数值，保留真实维度、来源表和情景。')
        expected_scene = window.get('annualScenario', 'BUDGET')
        if window.get('quotaYear') and code[:4] != window['quotaYear']:
            fail(f"年度额度须使用 {window['quotaYear']} 年的预算情景或用户指定的额度情景。")
        if (window.get('quotaYear') or window.get('annualScenario')) and not matches_scenario(fact, expected_scene):
            fail(f"年度额度情景须与本轮约定相符（{expected_scene}）；历史实际只用于计算月度权重。")
        if member in annual:
            fail(f'分项 {member} 的年度额度重复，请明确年度或来源范围。')
        annual[member] = fact
    names = annual_member_names(annual.values(), dimension)
    quota_years = sorted({f['dimensions']['DATATIME'][:4] for f in annual.values()})
    require_quota_members(window, names)
    resolved_places = allocation_places(annual.values(), window, basis.get('places'))
    if 'places' in basis and places != resolved_places:
        fail('分月结果的声明精度与本次编制精度不一致。')
    places = resolved_places
    quantum = Decimal(1).scaleb(-places)
    table = next((v for v in outputs if v.get('derivedId') == 'derived_' + str(v.get('pythonRunRef')) + '_' + basis['output'] and v.get('outputKind') in ('TABLE', 'CHART_DATA')), None)
    if not table:
        fail('请用 output 指定本次的逐项逐月表产物。')
    columns = basis['columns']
    entered = plan_values(table, columns, annual, coordinates={'memberNames': names, 'quotaYears': quota_years})
    if nonnegative_months(window, basis.get('planId')):
        for (member, period), value in entered.items():
            if value < 0:
                raise AnalysisError('ALLOCATION_CONSTRAINT_CONFLICT', f'{names.get(member, member)} {period} 的月度建议为 {value}，与已登记的非负要求冲突。请确认如何处理退款或调整分配依据。',
                                    {'member': member, 'period': period, 'amount': str(value), 'requiresSourceQuery': False})
    fixed = {rule['member']: rule for rule in basis.get('rules', [])}
    method = allocation_method(window, basis)
    by_share = method == 'HISTORY_SHARE'
    history_members, share_members = history_bound_members(window, names)
    if by_share and (not periods or len(set(periods)) != len(periods)
                     or any(not re.fullmatch(r'\d{4}Y00(?:0[1-9]|1[0-2])', p) for p in periods)):
        fail('历史占比需要互不重复且明确的参考月份。')
    if not set(fixed) <= annual.keys() or len(fixed) != len(basis.get('rules', [])):
        fail('固定规则须各自绑定到一个已确认的年度分项。')
    history_dims = window.get('historyDimensions', {})
    if history_dims and any(k not in f['dimensions'] or k in ('DATATIME', 'MD_SCENE', dimension, 'MD_CURRENCY', 'MD_ORG') for f in annual.values() for k in history_dims):
        fail('历史条件只能调整来源已定义的版本等条件，须保留同一业务对象及币种。')
    expected = {member: history_coordinate(fact, history_dims) for member, fact in annual.items()
                if by_share or member not in fixed or member in history_members}
    candidates = []
    for fact in inputs:
        coords = fact.get('dimensions') or {}
        member = coords.get(dimension)
        if member in expected and coords.get('DATATIME') in periods and history_coordinate(fact) == expected[member]:
            candidates.append(fact)
    used = set(table.get('inputRefs', []))
    per_member = {}
    for fact in history_records(candidates, scene, used, allow_empty=bool(window.get('emptyHistoryReads'))):
        per_member.setdefault(fact['dimensions'][dimension], []).append(fact)
    history_refs = set()
    history_basis = {}
    equal_estimates = []
    empty_sources = {}
    empty_positions = 0
    balance_proofs = {}
    for member, amount in annual.items():
        if amount['ref'] not in used:
            fail(f'{member} 的年度额度未绑定到此计划产物。')
        dims = amount['dimensions']
        year = dims['DATATIME'][:4]
        target = target_periods(window, year)
        amounts = {p: entered.get((member, p)) for p in target}
        if any(v is None for v in amounts.values()) or sum(amounts.values()) != Decimal(str(amount['value'])):
            fail(f'{member} 应逐月列出该年度日历内的所有金额，且合计等于来源年度额度。')
        if any(v != v.quantize(quantum) for v in amounts.values()):
            fail(f'{member} 的逐月金额超过本次声明的 {places} 位精度。')
        if not by_share and equal_months(window, basis.get('planId')) and amounts != allocate_periods(amount['value'], dict.fromkeys(target, 1), places=places):
            fail(f'{member} 的业务版应按用户指定的等额方式分月，尾差按编制精度处理。')
        if isinstance(scene, dict):
            for ref in used:
                fact = by_ref.get(ref) or {}
                pos = fact.get('dimensions', {}).get('DATATIME')
                if (pos in scene and fact.get('valueState') == 'PRESENT'
                        and history_coordinate(fact) == history_coordinate(amount, history_dims)
                        and not matches_scenario(fact, scene[pos])
                        and not any(r['dimensions']['DATATIME'] == pos and r.get('valueState') == 'PRESENT'
                                    for r in per_member.get(member, ()))):
                    fail(f'{member} 在 {pos} 使用了另一情景的金额。请用已登记的参考情景及其有依据的计算结果。')
        member_history = per_member.get(member, [])
        if not periods and (by_share or member in history_members):
            fail(f'{member} 需要已确认的业务分月规则或历史来源。')
        if periods and (by_share or member in history_members or member not in fixed or window.get('forecastBalancePeriods')):
            kind, weights, matched, empty = history_weights(
                member, amount, periods, member_history, window.get('emptyHistoryReads', ()), scene, history_dims)
            balances = reference_forecast_balances(window, amount, inputs, matched, empty)
            if balances:
                weights.update({p:Decimal(v['weight']) for p, v in balances.items()})
                if any(weights.values()):
                    kind = 'SOURCE_SHARES'
                needed = {ref for v in balances.values() for ref in v['inputRefs']}
                if not needed <= used:
                    fail(f'{member} 的月度预计缺少计算全年余额所用的输入。')
                balance_proofs[member] = balances
            refs = {f['ref'] for f in matched.values()}
            if not refs <= used:
                omitted = [p for p, f in matched.items() if f['ref'] not in used]
                fail(f'{member} 的计划未引用指定月份和情景的历史金额：' + '、'.join(omitted))
            history_refs.update(refs)
            empty_positions += len(empty)
            if empty:
                empty_sources[member] = empty
            if by_share or member in share_members or kind not in SHARE_BASES:
                history_basis[member] = kind
            if kind not in SHARE_BASES and member not in fixed and amounts == allocate_periods(amount['value'], dict.fromkeys(target, 1), places=places):
                equal_estimates.append(member)
            if (by_share or member in share_members) and kind in SHARE_BASES:
                calculated = allocate_periods(amount['value'], month_weights(weights, target, basis.get('missingMonthWeight'), basis.get('historyCombination', 'POOLED'), basis.get('yearWeights')), places=places, signed_weights=True)
                if amounts != calculated:
                    scenario_codes = {allocation_scenario(scene_at(scene, p)) for p in periods}
                    caption = {'ACTUAL': '实际', 'FORECAST': '预计', 'BUDGET': '预算'}.get(
                        next(iter(scenario_codes)), '历史') if len(scenario_codes) == 1 else '历史'
                    fail(f'{member} 的分配与用户指定的{caption}占比不符。')
        if member in fixed:
            weights = [Decimal(str(w)) for w in fixed[member]['weights']]
            if len(weights) != 12 or any(not w.is_finite() or w < 0 for w in weights) or not sum(weights):
                fail('固定规则按年度十二个月顺序给出非负份数，合计必须大于零。')
            weights = {p: weights[int(p[5:]) - 1] for p in target}
            if not sum(weights.values()):
                fail('固定规则在可编制月份内的份数合计为零。')
            price = Decimal(str(amount['value'])) / sum(weights.values()) if fixed[member].get('equalUnitPrice') else None
            try:
                expected = allocate_periods(amount['value'], weights, places=places, unit_price=price)
            except ValueError as exc:
                fail(str(exc))
            if amounts != expected:
                fail(f'{member} 的月度金额与已指定份数或生效月份不符。')
            continue
    if len(entered) != sum(len(target_periods(window, fact['dimensions']['DATATIME'][:4])) for fact in annual.values()):
        fail('计划表包含年度额度范围以外的时期。')
    verify_detail_tables(outputs, table, dimension, annual, entered)
    scopes = {member: annual_scope(fact) for member, fact in annual.items()}
    requested_method = method
    if by_share:
        method = 'HISTORY_SHARE' if all(k in SHARE_BASES for k in history_basis.values()) else 'GUIDED'
    return {'columns': columns, 'places': places, 'annualScopes': scopes,
            **({'historyDimensions': history_dims} if history_dims else {}),
            'quotaCoordinates': {m: comparable_quota(f) for m, f in annual.items()},
            **({'compareQuotaChanges': True} if window.get('compareQuotaChanges') else {}),
            **({'planId': basis['planId']} if basis.get('planId') else {}), 'memberNames': names, 'historyPeriod': window['quote'],
            'historyPeriods': list(periods),
            'periodScenarios': {p: allocation_scenario(scene_at(scene, p)) for p in periods},
            **({'nonnegativeMonths': True} if nonnegative_months(window, basis.get('planId')) else {}),
            **{key: window[key] for key in ('referencePeriods', 'calendarReceipts', 'forecastBalancePeriods') if key in window},
            **({'verifiedHistoryMembers': sorted(history_members)} if history_members else {}),
            'quotaYears': quota_years,
            **({'targetPeriods': {m: target_periods(window, fact['dimensions']['DATATIME'][:4]) for m, fact in annual.items()}} if 'calendarReceipts' in window else {}),
            **({'verifiedShareMembers': sorted(share_members)} if share_members else {}),
            'historyPositions': len(history_refs) + empty_positions, 'annualMembers': len(annual),
            **({'historyBasis': history_basis} if history_basis else {}),
            **({'equalEstimateMembers': equal_estimates} if equal_estimates else {}),
            **({'checkedHistoryShares': True, 'historyMonthCount': len(periods)} if by_share else {}),
            **({'emptyHistorySources': empty_sources} if empty_sources else {}),
            **({'requestedPlaces':window['requestedPlaces']} if 'requestedPlaces' in window else {}),
            **({'forecastBalances':balance_proofs} if balance_proofs else {}),
            'requestedMethod': requested_method,
            **({'checkedEqualMonths': True} if not by_share and equal_months(window, basis.get('planId')) else {}),
            'fixedRuleMembers': len(fixed), 'monthlyPositions': len(entered), 'method': method}

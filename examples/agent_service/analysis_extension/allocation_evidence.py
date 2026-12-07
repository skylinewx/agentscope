"""Verify declared monthly allocations against source coordinates and the user's historical window."""
import re
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, localcontext

from .budget_allocation import allocate_periods, base_unit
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
    if not history:
        return None
    previous = history[-1]
    if (state.get('selectedContextRefs') and previous.get('contextRef') not in state['selectedContextRefs']
            or (state.get('followupContext') or {}).get('mode') == 'NEW'):
        return None
    return requested_allocation_history(previous.get('request') or '')


def allocation_operand_window(state, spec, inputs, active):
    """Use a separately selected historical input series to rebuild the comparison plan."""
    if not active or not spec:
        return active
    previous = previous_allocation_window(state) if spec.get('method') == 'HISTORY_SHARE' else None
    if previous and previous['periods'] == active['periods']:
        previous = None
    if caption := spec.get('historyPeriod'):
        periods = declared_months(caption, caption)['periods']
        if periods == active['periods']:
            return active
        if previous and periods == previous['periods']:
            return {**previous, 'requiredMethod': 'HISTORY_SHARE'}
        raise AnalysisError('ALLOCATION_PERIOD', '本版用本轮指定的月度实际。对照版的逐月原值从 baseline 读取。',
                            {'method': spec.get('method'), 'historyPeriod': active['quote'],
                             'periods': active['periods'], 'next': '用本轮实际窗口准备输入，然后按此 historyPeriod 登记计算。'})
    if previous:
        historical = {p for row in inputs if actual_scene((row.get('dimensions') or {}).get('MD_SCENE'), [row])
                      and (p := period_code(row['dimensions'].get('DATATIME'))) and p[4] == 'Y'}
        if historical and historical <= set(previous['periods']):
            return {**previous, 'requiredMethod': 'HISTORY_SHARE'}
        if historical.intersection(previous['periods']) and historical.intersection(active['periods']):
            raise AnalysisError('ALLOCATION_PERIOD', '已选输入包含两版的月度实际。用 monthlyPlan.historyPeriod 选择本次计算依据。',
                                {'choices': [previous['quote'], active['quote']], 'requiresSourceQuery': False})
    return active


def declared_months(quote, question):
    from .budget_period_selection import source_period_text
    normalized = lambda value: ''.join(value.split()) if isinstance(value, str) else ''
    q = normalized(quote)
    match = re.fullmatch(r'(\d{4})年(?:度?(?:全年)?|前(\d{1,2})个月|(\d{1,2})月?[—–~～至到-](\d{1,2})月)', q)
    full = normalized(question)
    has_bound = not match or match[2] or match[4] or '全年' in q
    source = source_period_text(quote, question)
    if not match or not source or (not has_bound and re.search(re.escape(q) + r'(?:前\d+个月|\d+月?[—–~～至到-]|\d+月)', full)):
        raise AnalysisError('ALLOCATION_PERIOD', '请引用本轮指定的历史年度、前几个月或起止月的原文。')
    first, last = int(match[3] or 1), int(match[2] or match[4] or 12)
    if not 1 <= first <= last <= 12:
        raise AnalysisError('ALLOCATION_PERIOD', '历史月份必须处于该年度的 1 至 12 月。')
    return {'quote': source, 'periods': [f'{match[1]}Y{m:04d}' for m in range(first, last + 1)]}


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
    # Two different historical windows still require an explicit choice from the agent.
    years = r'(?<!\d)(?:19|20)\d{2}\s*年'
    span = r'(?:\s*(?:全年|前\s*\d{1,2}\s*个\s*月|\d{1,2}\s*月?\s*[—–~～至到-]\s*\d{1,2}\s*月))?'
    windows = {}
    for match in re.finditer('(' + years + span + r')\s*(?:的\s*)?(?:(?:各分项|各项|各月|月度|逐月)\s*)*(?:实际|实绩)', question):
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
                  proof.get('requestedMethod') or proof.get('method'), proof.get('historyPeriod'))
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


def _covers_history(quote, window):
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
    proofs = [v['allocationEvidence'] for v in artifact.get('derivedValues', [])
              if (v.get('allocationEvidence') or {}).get('historyPeriod') == window['quote']
              and matches_quota_year(v)
              and (not window.get('deliveredOutputRef') or v.get('derivedId') == window['deliveredOutputRef'])
              and (not window.get('periods') or 'historyMonthCount' not in v['allocationEvidence']
                   or v['allocationEvidence']['historyMonthCount'] == len(window['periods']))
              and complete_history_proof(v['allocationEvidence'], required=window.get('requiredMethod') == 'HISTORY_SHARE')]
    if window.get('requestedMembers'):
        proofs = [proof for proof in proofs if not missing_quota_members(window, proof.get('memberNames') or {})]
    if window.get('remainderHistory'):
        def covers_remainder(proof):
            names = proof.get('memberNames') or {}
            required, _ = history_bound_members(window, names)
            return bool(names) and (complete_history_proof(proof, required=True)
                                    or required.issubset(proof.get('verifiedHistoryMembers', ())))
        proofs = [p for p in proofs if covers_remainder(p)]
    if window.get('comparisonHistoryPeriod') and not window.get('requiredMethods'):
        proofs = [p for p in proofs if p.get('comparison', {}).get('previousAmounts')
                  and _covers_history(p['comparison'].get('historyPeriod'),
                                      declared_months(window['comparisonHistoryPeriod'], window['comparisonHistoryPeriod']))]
    if window.get('memberShareInstructions'):
        proofs = [p for p in proofs if all(code in p.get('verifiedShareMembers', []) or p.get('checkedHistoryShares')
                  for code, name in p.get('memberNames', {}).items()
                  if any(name in clause for clause in window['memberShareInstructions']))]
    if allowed:
        proofs = [proof for proof in proofs if (window.get('requiredMethods') and complete_history_proof(proof, required=True))
                  or (proof.get('method') == 'GUIDED' and (proof.get('comparison', {}).get('analysisRef'),
                       proof.get('comparison', {}).get('outputRef')) in allowed)]
    if not proofs:
        return False
    if window.get('requestedPlaces') is not None:
        proofs = [p for p in proofs if p.get('places', 2) == window['requestedPlaces']]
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


def plan_values(table, columns, members):
    amounts = {}
    for row in table['rows']:
        values = row_values(row, table['columns'])
        period = period_code(values.get(columns['period']))
        if not period or period[4] != 'Y':
            raise AnalysisError('ALLOCATION_EVIDENCE', '计划的时期列使用带年份的逐月数据时期。')
        if 'memberColumns' in columns:
            if set(columns['memberColumns']) != set(members) or len(set(columns['memberColumns'].values())) != len(members):
                raise AnalysisError('ALLOCATION_EVIDENCE', '宽表中的各分项列与已选年度分项需一一对应。')
            items = columns['memberColumns'].items()
        else:
            items = [(values.get(columns['member']), columns['amount'])]
        for member, field in items:
            if member not in members or (member, period) in amounts:
                raise AnalysisError('ALLOCATION_EVIDENCE', '计划包含重复的或年度额度范围以外的分项与月份。')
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
    if not complete_history_proof(basis) or not basis.get('annualScopes') or stored_quota_scopes(basis, prior) != proof['annualScopes']:
        raise AnalysisError('ALLOCATION_BASELINE', '请选择已核验、年度额度及分项范围相同的历史方案。历史依据不完整时先补齐原计划。')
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
    current = plan_values(table, proof['columns'], members)
    old = plan_values(previous, basis['columns'], members)
    if current.keys() != old.keys():
        raise AnalysisError('ALLOCATION_BASELINE', '比较的两份方案必须逐分项覆盖相同的实际月份。')
    changes = {key: value - old[key] for key, value in current.items()}
    maximum = max(abs(change) for change in changes.values())
    return {'analysisRef': prior['analysisRef'], 'outputRef': output_ref, 'historyPeriod': basis['historyPeriod'],
            'baselineOrigin': 'PUBLISHED' if prior.get('publicationState') == 'PUBLISHED' else 'RECONSTRUCTED',
            'positions': len(changes), 'maximumAbsoluteChange': str(maximum),
            'previousAmounts': {member: {p: str(old[member, p]) for m, p in old if m == member}
                                for member in members},
            'largestChanges': [{'member': m, 'period': p, 'previous': str(old[m,p]), 'current': str(current[m,p]),
                                'difference': str(diff)} for (m,p), diff in sorted(changes.items()) if abs(diff) == maximum]}


def referenced_history_plan(service, basis, inputs):
    if basis.get('method') != 'GUIDED' or not service.turn:
        return None
    selected = {row['ref']: row for row in inputs if row.get('ref') in basis['annualRefs']}
    if len(selected) != len(basis['annualRefs']):
        return None
    scopes = {}
    for row in selected.values():
        member = (row.get('dimensions') or {}).get(basis['memberDimension'])
        if not member or not row.get('bindingRef') or row.get('valueState') != 'PRESENT':
            return None
        scopes[member] = annual_scope(row)
    return historical_baseline(service, scopes, service.turn.state.get('request', ''))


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


def allocation_review_evidence(table):
    proof = table.get('allocationEvidence') or {}
    evidence = {k: proof[k] for k in ('method', 'requestedMethod', 'annualMembers', 'memberNames', 'places',
                'historyPeriod', 'monthlyPositions', 'historyPositions', 'fixedRuleMembers') if k in proof}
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
                matches.append({'analysisRef': ref, 'outputRef': table['derivedId'], 'historyPeriod': proof['historyPeriod'],
                                'baseline': {k: comparison[k] for k in ('analysisRef', 'outputRef')}})
    return matches[0] if len(matches) == 1 else None


def history_plan_choices(service, request):
    if not (_compares_history(request) or continues_allocation(request)):
        return []
    contexts = service.turn.state.get('businessContexts', []) if service.turn else []
    cited = re.findall(r'ana_[a-zA-Z0-9]+:\d+', request)
    if not cited and _PREVIOUS_PLAN.search(request):
        # A relative reference belongs to the preceding delivery, even if that delivery has no plan.
        contexts = [c for c in contexts if c.get('status') in ('DIRECT', 'READY', 'PARTIAL')][-1:]
    refs = dict.fromkeys(cited or [c['analysisRef'] for c in contexts if c.get('analysisRef') and c.get('status') == 'READY'])
    choices = []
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
            if _historical_proposal(proof):
                choices.append((ref, {**product, 'allocationEvidence':{**proof, 'annualScopes':stored_quota_scopes(proof,prior)}}))
    return choices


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
    if basis.get('memberDimension') and basis.get('historyScenario'):
        refs = set(basis.get('annualRefs', []))
        quotas = [r for r in run.get('inputRecords', []) if r.get('ref') in refs]
        coordinates = {(r['dimensions'].get('DATATIME'), r['dimensions'].get('MD_SCENE')) for r in quotas}
        if len(coordinates) == 1 and {r['dimensions'].get(basis['memberDimension']):annual_scope(r) for r in quotas} == stored_quota_scopes(proof, prior or {}):
            period, scene = coordinates.pop()
            guided = {'method':'GUIDED','annualPeriod':period,'annualScenario':scene,
                      'memberDimension':basis['memberDimension'],'members':list(proof['annualScopes']),
                      'historyScenario':basis['historyScenario'],'places':proof['places'],'baseline':baseline}
    return {'baseline': baseline, **({'guidedPlan':guided} if guided else {}),
            'members':proof.get('memberNames') or {m:m for m in proof['annualScopes']},
            'historyPeriod':proof['historyPeriod'], **({'previousAmounts':monthly} if monthly else {})}


def missing_quota_members(window, names):
    covered = {''.join(str(value).split()) for value in (*names, *names.values())}
    return [name for name in window.get('requestedMembers', []) if ''.join(name.split()) not in covered]


def history_bound_members(window, names):
    """Bind the historical instruction to member identities from the selected form."""
    shares = window.get('memberShareInstructions', ())
    exact = {code for code, name in names.items() if any(name in clause for clause in shares)}
    if not window.get('remainderHistory'):
        return exact, exact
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
    return remainder | exact, exact


def allocation_method(window, specification):
    if window.get('requiredMethod') == 'HISTORY_SHARE':
        return 'HISTORY_SHARE'
    method = specification.get('method', 'GUIDED')
    if window.get('fixedScheduleInstructions') and specification.get('rules') and not window.get('requiredMethods'):
        # A single plan can combine named payment schedules and historical weights.
        return 'GUIDED'
    return method


def task_allocation_window(question, declared, existing, inherited, share_quote=None):
    window = None
    if declared is not None:
        if isinstance(declared, str) and ''.join(declared.split()) in ''.join(question.split()):
            # A quoted source label may include the actual-value caption after the dates.
            declared = re.sub(r'(?:的\s*)?(?:(?:逐月|月度|各月)\s*)?实际(?:数|值|支出|发生额)?\s*$', '', declared).rstrip()
        try:
            window = declared_months(declared, question)
        except AnalysisError:
            # Only an already delivered plan may supply a window omitted from the follow-up.
            if not inherited or declared_months(declared, declared)['periods'] != inherited['periods']:
                raise
            window = inherited
    requested = requested_allocation_history(question)
    if requested and window and requested['periods'] != window['periods']:
        raise AnalysisError('ALLOCATION_PERIOD', '本轮明确指定了分月依据的实际期间。历史方案的期间用于对照该方案。',
                            {'historyPeriod': requested['quote'], 'periods': requested['periods']})
    window = window or requested or existing or inherited
    if not window:
        return None
    window = {k:v for k,v in window.items() if k != 'requestedPlaces'}
    if (places := requested_allocation_places(question)) is not None:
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
    # Only a list explicitly defined as the membership of this plan fixes its requested rows.
    # Lists of exceptions and alternative business rules remain local to their own clauses.
    stated = re.search(r'(?:[这共各]\s*)?(?:[一二三四五六七八九十百\d]+)?(?:个分项|个项目|个科目|项费用|项|个费用项目)(?:分别是|分别为|包括|包含)([^，,。；;！？!?\n]+)', question)
    if stated:
        members = [part.strip().strip('“”《》') for part in stated[1].split('、')]
        if len(members) >= 2 and all(members):
            window = {**window, 'requestedMembers': list(dict.fromkeys(members))}
    # Bind the calculation to the current instruction. A comparison with a previous
    # historical plan or a mention of last year's costs does not select that method.
    # Resolve "取全年实际，按各月占比拆分" against its source clause, but do not
    # carry that reference across a change of subject, a prior plan, or a negation.
    historical = r'历史|实际|去年|上年|往年|同期'
    share = r'(?:占比|比重|比例|权重|实际(?:逐月|月度|各月)?(?:支出|支付|发生额)(?:的)?(?:逐月|月度|各月)?(?:节奏|分布))'
    selects = r'(?:按(?:照)?|根据|依照|采用|沿用|参照|基于|以|用)'
    previous = ''
    instructions = []
    guided = []
    member_share = []
    for clause in clauses:
        if re.search(r'不要|无需|不用|不再|不按|不采用|不使用|不参考|不要求|不必|上一版|上版|原方案|(?:与|和|对比|比较)历史版', clause):
            previous = ''
            continue
        if re.search(selects + r'(?:自己|各自).{0,45}实际(?:支出|发生额|金额|数)(?:来|去)?(?:拆|分)', clause):
            member_share.append(clause)
        elif re.search(selects + r'.{0,55}?' + share, clause) and re.search(historical, clause):
            instructions.append(clause)
        elif (previous and re.search(historical, previous)
              and re.search(selects + r'(?:其|这组|上述|各个|各|逐|每|月度|月份|月|自|的)*' + share, clause)):
            instructions.append(previous + '，' + clause)
        if re.search(r'等额|均摊|平均分[配摊]|平均拆分|业务(?:安排|建议|判断|规则|节奏)|AI建议|由AI', clause, re.I):
            if not re.search(r'如果|若|全零|为空|没有历史', clause):
                guided.append(clause)
        previous = clause
    fixed_members = []
    for sentence in re.split(r'[。；;！？!?\n]', compact):
        parts = re.split('[，,]', sentence)
        for i, clause in enumerate(parts):
            if clause not in member_share and re.search(r'(?:\d+|[一二三四五六七八九十两]+)条|各(?:确认|计入|分摊|承担)?一半|等额|均摊', clause):
                # A following month clause can finish the preceding member's settlement rule.
                fixed_members.append((parts[i-1] + '，' if i and re.search(r'结算|支付|缴纳|结付', parts[i-1]) else '') + clause)
    if fixed_members and member_share:
        window = {**window, 'memberShareInstructions': member_share}
    if not fixed_members:
        instructions.extend(member_share)
    if share_quote is not None:
        quote = ''.join(share_quote.split())
        parts = [p for p in re.split(r'[，,。；;！？!?\n]', quote) if re.search(share, p)]
        guided_reference = fixed_members and not (instructions or member_share or parts)
        if not quote or quote not in compact or not (guided_reference or any(p in i for p in parts for i in instructions)
                                                      or any(i in quote or quote in i for i in member_share)):
            raise AnalysisError('ALLOCATION_PERIOD', '仅在用户要求按历史占比分月时填写 historyShareQuote；'
                                '历史实际仅作业务判断参考时，保留 historyPeriod 并省略 historyShareQuote。')
    dual = (re.search(r'(?:两|二|2)(?:个|套|种|份)?(?:版本|版|方案)|另一版|第二版|方案[二2]|分别(?:给|编|列|出|按)', compact)
            or sum('一版' in part for part in clauses) >= 2)
    if guided and (dual or continues_allocation(question)):
        equal = any(re.search(r'(?:另一版|第二版|一版|方案[二2]|业务版|建议版|AI版|^)(?:方案|业务建议|业务版|AI建议|由AI|按|按月|逐月|每月|各月|全年|预算|金额|用|采用|做|给|以|编制|直接|都|则|为|[：:、])*'
                              r'(?:等额|均摊|平均分[配摊]|平均拆分)', c, re.I) for c in guided)
        if instructions and dual:
            window = {k: v for k, v in window.items() if k != 'requiredMethod'}
            return {**window, 'requiredMethods': ['HISTORY_SHARE', 'GUIDED'], **({'guidedEqual': True} if equal else {})}
        if equal and not instructions and not member_share and inherited and continues_allocation(question):
            return {**{k:v for k,v in window.items() if k not in ('requiredMethod','requiredMethods')}, 'guidedEqual': True}
    if existing and existing.get('requiredMethods'):
        return existing
    if instructions or existing and existing.get('requiredMethod') == 'HISTORY_SHARE':
        return {**window, 'requiredMethod': 'HISTORY_SHARE'}
    if fixed_members and (member_share or any(re.search(r'其余|其他|剩余', c) for c in clauses)):
        remainder = any(re.search(r'其余|其他|剩余', c) and re.search(historical, c) for c in clauses)
        return {**window, 'fixedScheduleInstructions': fixed_members, **({'remainderHistory': True} if remainder else {})}
    return window


def historical_baseline(service, scopes, request):
    """Resolve the historical allocation named by the user, within this owner and exact quota scope."""
    available = history_plan_choices(service, request)
    state = service.turn.state if service.turn else {}
    previous = previous_allocation_window(state)
    if previous:
        available = [(ref, product) for ref, product in available
                     if _covers_history(product['allocationEvidence'].get('historyPeriod'), previous)]
    if previous and not any(product['allocationEvidence']['annualScopes'] == scopes for _, product in available):
        for ref in dict.fromkeys(state.get('buildRefs', ())):
            try:
                artifact = service.store.get_analysis(service.owner, ref)
            except AnalysisError as error:
                if error.code != 'NOT_FOUND':
                    raise
                continue
            for product in report_values(artifact):
                proof = product.get('allocationEvidence') or {}
                if (_historical_proposal(proof) and _covers_history(proof.get('historyPeriod'), previous)
                        and stored_quota_scopes(proof, artifact) == scopes):
                    available.append((ref, {**product, 'allocationEvidence':{**proof, 'annualScopes':scopes}}))
    choices = {}
    for ref, product in available:
        proof = product['allocationEvidence']
        if proof['annualScopes'] == scopes:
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
        if proof.get('method') != 'GUIDED' or not proof.get('annualScopes'):
            continue
        proof = {**proof, 'annualScopes': stored_quota_scopes(proof, artifact)}
        output = table['derivedId']
        previous = proof.get('comparison') or {}
        baseline = previous or pinned.get(output) or historical_baseline(service, proof['annualScopes'], request or '')
        if not baseline and frozen and frozen != request:
            baseline = historical_baseline(service, proof['annualScopes'], frozen)
        if baseline:
            references[output] = {key: baseline[key] for key in ('analysisRef', 'outputRef')}
            if not previous.get('previousAmounts'):
                prior = service.store.get_analysis(service.owner, baseline['analysisRef'])
                comparison = compare_allocation(proof, table, prior, baseline['outputRef'])
                products[index] = {**table, 'allocationEvidence': {**proof, 'comparison': comparison}}
    return {**artifact, 'derivedValues': products}, references


def history_coordinate(fact):
    dimensions = fact.get('dimensions') or {}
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
                and set(basis.values()) <= {'ACTUAL_SHARES', 'ALL_ZERO', 'NO_DATA', 'ZERO_OR_EMPTY'}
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
    names = proof.get('memberNames') or {}
    groups = {}
    for member, kind in (proof.get('historyBasis') or {}).items():
        if kind in reasons:
            equal = member in proof.get('equalEstimateMembers', ())
            groups.setdefault((kind, equal), []).append(names.get(member, member))
    return [f"{'、'.join(members)}在{proof['historyPeriod']}{reasons[kind]}。"
            + ('本版按月均摊，尾差按编制精度处理。' if equal else '') + '这部分月度金额为 AI 建议数，供业务部门选用。'
            for (kind, equal), members in groups.items()]


def history_weights(member, quota, periods, records, empty_reads=(), scene='ACTUAL'):
    """Return weights only after every requested month has an application receipt."""
    matched = {}
    for fact in records:
        period = fact['dimensions']['DATATIME']
        if (fact['dimensions'].get('MD_SCENE') != 'ACTUAL'
                and (fact.get('dimensionNames') or {}).get('MD_SCENE') not in ('实际', '实际数', '实际值')):
            raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 的历史占比需要实际情景。')
        if period in matched and matched[period]['ref'] != fact['ref']:
            raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 在 {period} 有多份历史来源，请确认口径。')
        if fact.get('valueState') not in ('PRESENT', 'NULL', 'NO_VALUE', 'NO_DATA'):
            raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 在 {period} 的历史实际尚未成功读取。', {'requiresSourceQuery': True})
        if (fact['valueState'] == 'PRESENT') != (fact.get('value') is not None):
            raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 在 {period} 的历史回执状态与返回值不一致。', {'requiresSourceQuery': True})
        matched[period] = fact
    empty = {}
    for read in empty_reads:
        if (read['scene'] == 'ACTUAL' and scene in ('ACTUAL', '实际', '实际数', '实际值')
                and (read['bindingRef'], read['measureCode'], read['dimensions']) == history_coordinate(quota)):
            for period in read['periods']:
                if period in periods:
                    empty[period] = read['sourceRef']
    if any(matched[p]['valueState'] == 'PRESENT' for p in matched.keys() & empty.keys()):
        raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 的同月实际同时有金额和空回执，请确认来源。')
    missing = [p for p in periods if p not in matched and p not in empty]
    if missing:
        raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 的历史占比缺少历史月份的成功取数回执：' + '、'.join(missing),
                            {'missingPeriods': missing, 'requiresSourceQuery': True})
    present = {p: Decimal(str(f['value'])) * weight_multiplier(f, quota) for p, f in matched.items()
               if f['valueState'] == 'PRESENT'}
    if any(not v.is_finite() or v < 0 for v in present.values()):
        raise AnalysisError('ALLOCATION_EVIDENCE', f'{member} 的历史金额含负数或无效值，请确认冲销等业务口径。')
    if any(present.values()):
        basis = 'ACTUAL_SHARES'
    elif not present:
        basis = 'NO_DATA'
    else:
        basis = 'ALL_ZERO' if len(present) == len(periods) else 'ZERO_OR_EMPTY'
    # An explicitly empty month contributes no weight. Its source value stays empty.
    return basis, {p: present.get(p, Decimal(0)) for p in periods}, matched, {p:r for p,r in empty.items() if p not in matched}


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


def history_records(candidates, scene, preferred_refs=()):
    try:
        return distinct_observations(select_facts(candidates, {'MD_SCENE': scene}, []), preferred_refs)
    except AnalysisError as error:
        if error.code == 'UNKNOWN_FILTER_MEMBER' and scene in ('ACTUAL', '实际', '实际数', '实际值'):
            return []
        raise


def actual_scene(scene, records):
    return scene in ('ACTUAL', '实际', '实际数', '实际值') or bool(records) and all(
        (r.get('dimensionNames') or {}).get('MD_SCENE') in ('实际', '实际数', '实际值') for r in records)


def month_weights(history, target, missing_weight):
    by_month = {p[-4:]: v for p, v in history.items()}
    weights = {p: by_month[p[-4:]] for p in target if p[-4:] in by_month}
    if len(weights) == len(target):
        return weights
    if missing_weight != 'OBSERVED_MEAN':
        raise AnalysisError('ALLOCATION_EVIDENCE', '历史窗口覆盖部分月份，请明确窗口外月份的权重，可选 OBSERVED_MEAN。')
    mean = sum(by_month.values()) / len(by_month)
    return {p: weights.get(p, mean) for p in target}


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
        if len(months) != 12 or len(labels) != 1:
            continue
        rows = []
        for row in table['rows']:
            values = row_values(row, columns)
            try:
                amounts = tuple(Decimal(str(values[months[i]])) for i in range(1, 13))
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
    def fail(message):
        raise AnalysisError('ALLOCATION_EVIDENCE', message)
    dimension, scene = basis['memberDimension'], basis['historyScenario']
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
        if window.get('quotaYear') and (code[:4] != window['quotaYear'] or
                (dims.get('MD_SCENE') != 'BUDGET' and (fact.get('dimensionNames') or {}).get('MD_SCENE') not in ('预算', '预算数', '预算值'))):
            fail(f"年度额度须使用 {window['quotaYear']} 年的预算情景；历史实际只用于计算月度权重。")
        if member in annual:
            fail(f'分项 {member} 的年度额度重复，请明确年度或来源范围。')
        annual[member] = fact
    if window.get('requestedMembers') and (missing := missing_quota_members(window, annual_member_names(annual.values(), dimension))):
        raise AnalysisError('ALLOCATION_EVIDENCE', '分月方案尚缺用户点名分项的年度额度。',
                            {'requiredInput': 'ANNUAL_QUOTAS', 'memberNames': missing})
    resolved_places = allocation_places(annual.values(), window, basis.get('places'))
    if 'places' in basis and places != resolved_places:
        fail('分月结果的声明精度与本次编制精度不一致。')
    places = resolved_places
    quantum = Decimal(1).scaleb(-places)
    table = next((v for v in outputs if v.get('derivedId') == 'derived_' + str(v.get('pythonRunRef')) + '_' + basis['output'] and v.get('outputKind') in ('TABLE', 'CHART_DATA')), None)
    if not table:
        fail('请用 output 指定本次的逐项逐月表产物。')
    columns = basis['columns']
    entered = plan_values(table, columns, annual.keys())
    fixed = {rule['member']: rule for rule in basis.get('rules', [])}
    method = allocation_method(window, basis)
    by_share = method == 'HISTORY_SHARE'
    labels = annual_member_names(annual.values(), dimension)
    history_members, share_members = history_bound_members(window, labels)
    if by_share and (not periods or len(set(periods)) != len(periods) or len({p[:4] for p in periods}) != 1
                     or any(not re.fullmatch(r'\d{4}Y00(?:0[1-9]|1[0-2])', p) for p in periods)):
        fail('历史占比需要同一历史年度内明确的月份。')
    if not set(fixed) <= annual.keys() or len(fixed) != len(basis.get('rules', [])):
        fail('固定规则须各自绑定到一个已确认的年度分项。')
    expected = {member: history_coordinate(fact) for member, fact in annual.items()
                if by_share or member not in fixed or member in history_members}
    candidates = []
    for fact in inputs:
        coords = fact.get('dimensions') or {}
        member = coords.get(dimension)
        if member in expected and coords.get('DATATIME') in periods and history_coordinate(fact) == expected[member]:
            candidates.append(fact)
    used = set(table.get('inputRefs', []))
    per_member = {}
    for fact in history_records(candidates, scene, used):
        per_member.setdefault(fact['dimensions'][dimension], []).append(fact)
    history_refs = set()
    history_basis = {}
    equal_estimates = []
    empty_sources = {}
    empty_positions = 0
    for member, amount in annual.items():
        if amount['ref'] not in used:
            fail(f'{member} 的年度额度未绑定到此计划产物。')
        dims = amount['dimensions']
        year = dims['DATATIME'][:4]
        target = [f'{year}Y{i:04d}' for i in range(1, 13)]
        amounts = {p: entered.get((member, p)) for p in target}
        if any(v is None for v in amounts.values()) or sum(amounts.values()) != Decimal(str(amount['value'])):
            fail(f'{member} 应逐月列出该年度的 12 个金额，且合计等于来源年度额度。')
        if any(v != v.quantize(quantum) for v in amounts.values()):
            fail(f'{member} 的逐月金额超过本次声明的 {places} 位精度。')
        if not by_share and window.get('guidedEqual') and amounts != allocate_periods(amount['value'], dict.fromkeys(target, 1), places=places):
            fail(f'{member} 的业务版应按用户指定的等额方式分月，尾差按编制精度处理。')
        member_history = per_member.get(member, [])
        no_positive_history = (member not in fixed and actual_scene(scene, member_history)
                               and all(f.get('valueState') != 'PRESENT' or f.get('value') is not None
                                       and Decimal(str(f['value'])) == 0 for f in member_history))
        if by_share or member in history_members or no_positive_history:
            kind, weights, matched, empty = history_weights(
                member, amount, periods, member_history, window.get('emptyHistoryReads', ()), scene)
            refs = {f['ref'] for f in matched.values()}
            if not refs <= used:
                omitted = [p for p, f in matched.items() if f['ref'] not in used]
                fail(f'{member} 的计划未引用指定月份的历史实际：' + '、'.join(omitted))
            history_refs.update(refs)
            empty_positions += len(empty)
            if empty:
                empty_sources[member] = empty
            if by_share or member in share_members or kind != 'ACTUAL_SHARES':
                history_basis[member] = kind
            if kind != 'ACTUAL_SHARES' and Decimal(str(amount['value'])) >= 0 and any(v < 0 for v in amounts.values()):
                fail(f'{member} 的正额度建议应分配为非负月度金额。')
            if kind != 'ACTUAL_SHARES' and member not in fixed and amounts == allocate_periods(amount['value'], dict.fromkeys(target, 1), places=places):
                equal_estimates.append(member)
            if (by_share or member in share_members) and kind == 'ACTUAL_SHARES':
                calculated = allocate_periods(amount['value'], month_weights(weights, target, basis.get('missingMonthWeight')), places=places)
                if amounts != calculated:
                    fail(f'{member} 的分配与用户指定的历史实际占比不符。')
        if member in fixed:
            weights = [Decimal(str(w)) for w in fixed[member]['weights']]
            if len(weights) != 12 or any(not w.is_finite() or w < 0 for w in weights) or not sum(weights):
                fail('固定规则按年度十二个月顺序给出非负份数，合计必须大于零。')
            price = Decimal(str(amount['value'])) / sum(weights) if fixed[member].get('equalUnitPrice') else None
            try:
                expected = allocate_periods(amount['value'], dict(zip(target, weights)), places=places, unit_price=price)
            except ValueError as exc:
                fail(str(exc))
            if amounts != expected:
                fail(f'{member} 的月度金额与已指定份数或生效月份不符。')
            continue
        if by_share or no_positive_history:
            continue
        matched = {}
        for fact in per_member.get(member, []):
            p = fact['dimensions']['DATATIME']
            if fact.get('valueState') not in ('PRESENT', 'NULL', 'NO_VALUE', 'NO_DATA') or fact['ref'] not in used:
                continue
            if p in matched and matched[p]['ref'] != fact['ref']:
                fail(f'{member} {p} 有多份历史记录，请按原数据表及固定条件选择。')
            matched[p] = fact
        missing = [p for p in periods if p not in matched or matched[p]['ref'] not in used]
        if missing:
            fail(f'{member} 的计划缺少下列历史时期的来源引用：' + '、'.join(missing))
        history_refs.update(f['ref'] for f in matched.values())
    if len(entered) != 12 * len(annual):
        fail('计划表包含年度额度范围以外的时期。')
    verify_detail_tables(outputs, table, dimension, annual, entered)
    scopes = {member: annual_scope(fact) for member, fact in annual.items()}
    names = annual_member_names(annual.values(), dimension)
    requested_method = method
    if by_share:
        method = 'HISTORY_SHARE' if all(k == 'ACTUAL_SHARES' for k in history_basis.values()) else 'GUIDED'
    return {'columns': columns, 'places': places, 'annualScopes': scopes, 'memberNames': names, 'historyPeriod': window['quote'],
            'historyPeriods': list(periods),
            **({'verifiedHistoryMembers': sorted(history_members)} if history_members else {}),
            'quotaYears': sorted({f['dimensions']['DATATIME'][:4] for f in annual.values()}),
            **({'verifiedShareMembers': sorted(share_members)} if share_members else {}),
            'historyPositions': len(history_refs) + empty_positions, 'annualMembers': len(annual),
            **({'historyBasis': history_basis} if history_basis else {}),
            **({'equalEstimateMembers': equal_estimates} if equal_estimates else {}),
            **({'checkedHistoryShares': True, 'historyMonthCount': len(periods)} if by_share else {}),
            **({'emptyHistorySources': empty_sources} if empty_sources else {}),
            'requestedMethod': requested_method,
            **({'checkedEqualMonths': True} if not by_share and window.get('guidedEqual') else {}),
            'fixedRuleMembers': len(fixed), 'monthlyPositions': len(entered), 'method': method}

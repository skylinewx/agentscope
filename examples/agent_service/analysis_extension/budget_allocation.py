"""Budget allocation helpers shared by the isolated worker and host verification."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from fractions import Fraction

if __package__:
    from .numeric_policy import decimal_value
else:
    from numeric_policy import decimal_value


def historical_month_weights(history, targets, missing=None, combination='POOLED', year_weights=None):
    """Combine comparable months using their full source periods. None is an observed empty cell."""
    years = {}
    for period, value in history.items():
        years.setdefault(period[:4], {})[period[5:]] = None if value is None else Decimal(str(value))
    if not years or combination not in ('POOLED', 'YEAR_SHARES'):
        raise ValueError('请选择已取得历史回执的年度及其合并方式。')
    if year_weights is not None and (set(year_weights) != set(years) or
            any(not Decimal(str(v)).is_finite() or Decimal(str(v)) < 0 for v in year_weights.values())
            or not any(Decimal(str(v)) for v in year_weights.values())):
        raise ValueError('年度权重须覆盖每个选定历史年度，且为非负数，合计大于零。')
    months = {p[5:] for p in targets}
    result = dict.fromkeys(months, Decimal(0))
    covered = set()
    has_nonzero_source = False
    for year, values in years.items():
        observed = [v for v in values.values() if v is not None]
        if missing == 'OBSERVED_MEAN' and observed:
            mean = sum(observed) / len(observed)
            weights = {m: values[m] if values.get(m) is not None else mean for m in months}
        else:
            weights = {m: v or Decimal(0) for m, v in values.items() if m in months}
        covered.update(weights)
        total = sum(weights.values())
        factor = Decimal(str(year_weights[year])) if year_weights is not None else Decimal(1)
        has_nonzero_source |= bool(factor and any(observed))
        if combination == 'YEAR_SHARES' and factor and not total and any(weights.values()):
            raise ValueError(f'{year} 年正负金额抵销后净额为零，无法计算该年度占比。')
        for month, value in weights.items():
            result[month] += factor * (value / total if combination == 'YEAR_SHARES' and total else value)
    if covered != months and missing != 'ZERO':
        raise ValueError('历史窗口覆盖部分月份，请明确窗口外月份的权重，可选 OBSERVED_MEAN。')
    if has_nonzero_source and not sum(result.values()):
        raise ValueError('选定历史的合并权重净额为零，无法按净额占比分摊。')
    return {p: result[p[5:]] for p in targets}


def base_unit(row, other=None):
    factors = {'分': Decimal('0.01'), '角': Decimal('0.1'), '元': 1, '千元': 1000, '万元': 10000, '亿元': 100000000}
    label = row.get('unit') or ''
    if not label and ((row.get('dimensions') or {}).get('MD_CURRENCY') == 'CNY' or (other or {}).get('unit') in factors):
        label = '元'
    scale = row.get('scale')
    try:
        scale = Decimal(str(1 if scale is None else scale))
        if not scale.is_finite() or scale <= 0:
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError('历史金额来源倍率必须是正数。') from None
    return ('元' if label in factors else label), Decimal(factors.get(label, 1)) * scale


def period_weights(records, member_dimension, member, periods, *, dimensions=None):
    """Select one source value for each actual period of one confirmed budget member."""
    if not periods or len(periods) != len(set(periods)) or not member_dimension or not member:
        raise ValueError('历史权重需要一个明确分项和无重复的时期列表。')
    selected = {}
    first = None
    for item in records:
        dims = item.get('dimensions') or {}
        period = dims.get('DATATIME') or item.get('period')
        if (dims.get(member_dimension) != member or period not in periods or
                any(dims.get(k) != v for k, v in (dimensions or {}).items())):
            continue
        ref = item.get('ref')
        if not ref or period in selected and selected[period][0] != ref:
            raise ValueError(f'分项 {member} 在 {period} 的来源不唯一，请明确表、情景及固定维度。')
        if item.get('valueState') != 'PRESENT' or item.get('value') is None:
            raise ValueError(f'分项 {member} 在 {period} 缺少有值的历史权重。')
        if first is None or not first.get('unit') and item.get('unit'):
            first = item
        selected[period] = (ref, item)
    missing = [p for p in periods if p not in selected]
    if missing:
        raise ValueError(f'分项 {member} 缺少历史时期：' + '、'.join(missing))
    units = {p: base_unit(item, first) for p, (_, item) in selected.items()}
    if len({unit for unit, scale in units.values()}) != 1:
        raise ValueError('所选历史记录的计量单位不可比。')
    return {p: decimal_value(selected[p][1]['value']) * units[p][1] for p in periods}


def _calendar_method(row):
    proof = row.get('periodAggregation') or {}
    if isinstance(proof, dict) and proof.get('ruleSource'):
        return proof.get('method')
    declared = row.get('aggregation')
    return declared.upper() if isinstance(declared, str) else None


def remaining_forecast(annual, actuals, *, actual_scenario, target_period=None, as_of_period=None,
                       monthly_forecasts=(), actual_ytd=None):
    """Return a filed forecast or the uniquely determined residual for the requested month(s).

    as_of_period is the confirmed closing month. With no target, return the entire remaining
    interval. A single month, calendar quarter or explicit list selects part of that interval.
    Actuals are individual months; actual_ytd is an independently identified cumulative fact.
    """
    dims = annual.get('dimensions') or {}
    when = dims.get('DATATIME') or ''
    year, forecast_scene = when[:4], dims.get('MD_SCENE')
    if (len(year) != 4 or not year.isdigit() or when != year+'N0001' or not forecast_scene
            or not actual_scenario or forecast_scene == actual_scenario or not annual.get('ref')
            or annual.get('valueState') != 'PRESENT' or annual.get('value') is None
            or forecast_scene != 'FORECAST' and (annual.get('dimensionNames') or {}).get('MD_SCENE')
            not in ('预计', '预计数', '预计值', '预计完成')):
        raise ValueError('请绑定有金额的全年预计及不同的实际情景。')
    months = [year+f'Y{n:04d}' for n in range(1, 13)]
    # Preserve the original single-month call. Other cutoffs must come from the request or closing evidence.
    if as_of_period is None and target_period == months[-1]:
        as_of_period = months[-2]
    if as_of_period not in months:
        raise ValueError('请提供同年度已经确认结账的截止月份。')
    boundary = months.index(as_of_period) + 1
    closed, remaining = months[:boundary], months[boundary:]
    if not remaining:
        raise ValueError('全年已经结账，没有剩余待预计月份。')
    quarter_codes = {year+f'J{q+1:04d}': months[q*3:q*3+3] for q in range(4)}
    if target_period is None:
        targets = remaining
    elif isinstance(target_period, str):
        targets = quarter_codes.get(target_period, [target_period])
    else:
        targets = list(target_period)
    if not targets or len(set(targets)) != len(targets) or not set(targets) <= set(remaining):
        raise ValueError('预计目标须为结账后同一年内的不重复月份或完整季度。')
    targets = sorted(targets)
    def coordinate(row):
        return (row.get('bindingRef'), row.get('sourceMeasureCode') or row.get('measureCode'),
                {k:v for k,v in row.get('dimensions', {}).items() if k not in ('DATATIME','MD_SCENE')})
    identity = coordinate(annual)
    if not all(identity[:2]):
        raise ValueError('全年预计缺少表样或指标身份。')
    unit, factor = base_unit(annual)
    def read(row, scene):
        ctx = row.get('context') or {}
        annual_ctx = annual.get('context') or {}
        if (coordinate(row) != identity or row.get('dimensions', {}).get('MD_SCENE') != scene
                or any(k in ctx and k in annual_ctx and ctx[k] != annual_ctx[k] for k in ('sourceId','snapshotId'))
                or not row.get('ref') or _calendar_method(row) not in (None,'SUM')):
            raise ValueError('预计与实际须来自同一业务口径、相容的期间规则和指定的情景。')
        if (scene == actual_scenario and scene != 'ACTUAL' and
                (row.get('dimensionNames') or {}).get('MD_SCENE') not in ('实际','实际数','实际值')):
            raise ValueError('所选来源没有实际情景依据。')
        if row.get('valueState') in ('NULL','NO_VALUE','NO_DATA') and row.get('value') is None:
            return None
        if row.get('valueState') != 'PRESENT' or row.get('value') is None:
            raise ValueError('所选来源缺少成功的数值回执。')
        source_unit, scale = base_unit(row, annual)
        if source_unit != unit:
            raise ValueError('预计与实际的单位不可比。')
        return decimal_value(row['value']) * scale / factor
    def monthly_rows(rows, scene, allowed):
        values = {}
        for row in rows:
            p = (row.get('dimensions') or {}).get('DATATIME')
            if p not in allowed or p in values or row.get('periodMode') in ('YEAR_TO_DATE','CUMULATIVE'):
                raise ValueError('每个月份须在选定范围内且只有一个本月发生额。')
            values[p] = (read(row, scene), row['ref'])
        return {p: pair for p,pair in values.items() if pair[0] is not None}
    filed = monthly_rows(monthly_forecasts, forecast_scene, remaining)
    direct = all(p in filed for p in targets)
    if (not direct or len(targets) > 1) and _calendar_method(annual) != 'SUM':
        raise ValueError('全年预计来源须确认该指标可按月累加。')
    if direct:
        selected = [filed[p] for p in targets]
        value, refs = sum(v for v,_ in selected), [r for _,r in selected]
        method = 'FILED_FORECAST'
    else:
        # Subtract only amounts outside the requested interval. Filed months inside it are already included.
        outside = [p for p in remaining if p not in targets]
        if any(p not in filed for p in outside):
            raise ValueError('全年预计与已结账实际只能确定剩余期间合计。要单列部分月份，请先查其余月份已填报的预计，或另行编制分月建议。')
        if actual_ytd is not None:
            value_to_date = read(actual_ytd, actual_scenario)
            if ((actual_ytd.get('dimensions') or {}).get('DATATIME') != as_of_period
                    or actual_ytd.get('periodMode') != 'YEAR_TO_DATE' or value_to_date is None
                    or actual_ytd.get('missingPeriods') or actual_ytd.get('amountCoverage') in ('SUBTOTAL','NO_AMOUNT')):
                raise ValueError('累计来源须明确为截至本月的全年年初至今实际金额。')
            actual_refs = [actual_ytd['ref']]
        else:
            observed = monthly_rows(actuals, actual_scenario, closed)
            if set(observed) != set(closed):
                raise ValueError('已结账月份没有完整金额，请读取同口径的实际累计；保留原月的空值。')
            value_to_date, actual_refs = sum(observed[p][0] for p in closed), [observed[p][1] for p in closed]
        value = decimal_value(annual['value']) - value_to_date - sum(filed[p][0] for p in outside)
        refs = [annual['ref'], *actual_refs, *(filed[p][1] for p in outside)]
        method = 'ANNUAL_FORECAST_LESS_ACTUALS'
    result_dims = {k:v for k,v in dims.items() if k != 'DATATIME'}
    calendar_period = targets[0] if len(targets) == 1 else next((q for q, group in quarter_codes.items() if group == targets), None)
    if calendar_period:
        result_dims['DATATIME'] = calendar_period
    return {'value': value, 'unit': annual.get('unit'), 'dimensions': result_dims, 'periods': targets,
            'asOfPeriod': as_of_period, 'method': method, 'inputRefs': refs}


def allocate_periods(total, weights, *, fixed=None, places=2, unit_price=None, signed_weights=False):
    """Allocate in caller-specified period order; source facts and fixed amounts stay exact."""
    if not isinstance(weights, dict) or not weights or type(places) is not int or not 0 <= places <= 16:
        raise ValueError('请提供有序的时期权重和 0—16 位金额精度。')
    fixed = {} if fixed is None else fixed
    if not isinstance(fixed, dict) or not fixed.keys() <= weights.keys():
        raise ValueError('固定金额需要属于计划中的时期。')
    quantum = Decimal(1).scaleb(-places)
    def exact_amount(value):
        value = decimal_value(value)
        if value != value.quantize(quantum, rounding=ROUND_HALF_UP):
            raise ValueError('年度额度、固定金额或指定单价超过交付精度。')
        return value
    total = exact_amount(total)
    amounts = {p: exact_amount(v) for p, v in fixed.items()}
    active = {p: decimal_value(w) for p, w in weights.items() if p not in amounts}
    if not signed_weights and any(w < 0 for w in active.values()):
        raise ValueError('分配权重应为非负数；存在冲销或退费时需要另选并披露分配依据。')
    left = total - sum(amounts.values())
    if unit_price is not None:
        price = exact_amount(unit_price)
        amounts.update({p: exact_amount(price * w) for p, w in active.items()})
        if sum(amounts.values()) != total:
            raise ValueError('固定单价、数量与年度额度无法同时满足，请明确哪项可以调整。')
    elif not left:
        amounts.update(dict.fromkeys(active, Decimal(0)))
    else:
        if (total >= 0 and left < 0) or (total <= 0 and left > 0):
            raise ValueError('固定金额超出年度可分配额度。')
        weight_sum = sum(Fraction(w) for w in active.values())
        if not weight_sum:
            raise ValueError('剩余额度需要有值且合计大于零的权重。')
        units = int(abs(left) / quantum)
        exact = {p: units * Fraction(w) / weight_sum for p, w in active.items()}
        rounded = {p: (1 if n >= 0 else -1) * int(abs(n) + Fraction(1, 2)) for p, n in exact.items()}
        delta = units - sum(rounded.values())
        order = sorted(active, key=lambda p: exact[p] - rounded[p], reverse=delta > 0)
        for p in order[:abs(delta)]:
            rounded[p] += 1 if delta > 0 else -1
        sign = 1 if left > 0 else -1
        amounts.update({p: sign * n * quantum for p, n in rounded.items()})
    return {p: amounts[p].quantize(quantum, rounding=ROUND_HALF_UP) for p in weights}

"""Compile an explicitly chosen budget allocation into an auditable, ordinary Python run."""
import re

from .allocation_evidence import (actual_scene, allocation_decimal_context, quota_unit, allocation_method, allocation_places, annual_member_names,
                                  distinct_observations, history_bound_members, history_coordinate, history_records, history_weights, month_weights, weight_multiplier)
from .member_filters import resolve, select_facts, source_labels
from .models import AnalysisError
from .period_trends import period_code


def annual_period(value, inputs):
    code = period_code(value)
    if code or not isinstance(value, str):
        return code
    year = re.fullmatch(r'(\d{4})(?:年(?:度?(?:全年)?)|全年)?', ''.join(value.split()))
    if year:
        candidates = {(row.get('dimensions') or {}).get('DATATIME') for row in inputs}
        annual = {p for p in candidates if isinstance(p, str) and re.fullmatch(year[1] + r'N\d{4}', p)}
        if len(annual) == 1:
            return annual.pop()
    return None


def bind_plan_coordinates(spec, inputs, artifact):
    if 'annualRefs' in spec:
        refs = set(spec['annualRefs'])
        quotas = [r for r in inputs if r.get('ref') in refs]
    else:
        period = annual_period(spec.get('annualPeriod'), inputs)
        quotas = [r for r in inputs if period and (r.get('dimensions') or {}).get('DATATIME') == period]
    keys = {k for r in quotas for k in (r.get('dimensions') or {})}
    name = spec['memberDimension']
    if not keys:
        return spec
    refs = {r['ref'] for r in quotas}
    def definition(row):
        context = row.get('context') or {}
        return (row.get('bindingRef'), context.get('sourceId'), context.get('snapshotId'), context.get('schemaHash'))

    # A form cell and a batch read can expose the same table definition through different captures.
    definitions = {identity for identity in map(definition, quotas) if all(identity)}
    original = [r for r in (artifact or {}).get('facts', []) if r.get('factId') in refs or definition(r) in definitions]
    scopes = ((artifact or {}).get('scope') or {}).get('sourceScopes', [])
    bound = dict(spec)
    if name not in keys:
        (key, _), = resolve(keys, {}, source_labels(original, scopes), [(name, [])])
        bound['memberDimension'] = key
    # The same scenario member can have a caption on a batch receipt and only a code on the form cell.
    scenes = {}
    for r in original:
        scene = (r.get('dimensions') or {}).get('MD_SCENE')
        if scene:
            scenes.setdefault(scene, set()).add((r.get('dimensionNames') or {}).get('MD_SCENE') or scene)
    for field in ('annualScenario', 'historyScenario'):
        hint = spec.get(field)
        if hint and hint not in scenes and any(hint in values for values in scenes.values()):
            (_, members), = resolve({'MD_SCENE'}, {'MD_SCENE': scenes}, {}, [('MD_SCENE', [hint])])
            bound[field], = members
    return bound


def history_retry_plan(basis, window, inputs):
    """Offer the already selected history-share method only when all its frozen inputs verify."""
    if window.get('requiredMethod') != 'HISTORY_SHARE' and (basis.get('method') != 'HISTORY_SHARE' or basis.get('rules')):
        return None
    dimension = basis['memberDimension']
    records = {r.get('ref'): r for r in inputs}
    coordinates = [(records.get(ref, {}).get('dimensions') or {}) for ref in basis['annualRefs']]
    years = {(d.get('DATATIME'), d.get('MD_SCENE')) for d in coordinates}
    members = [d.get(dimension) for d in coordinates]
    if len(years) != 1 or not all(members) or len(set(members)) != len(members):
        return None
    period, scene = years.pop()
    if not period or not scene:
        return None
    method = 'HISTORY_SHARE' if window.get('requiredMethod') == 'HISTORY_SHARE' else basis['method']
    spec = {'method': method, 'annualPeriod': period, 'annualScenario': scene,
            'memberDimension': dimension, 'members': members, 'historyScenario': basis['historyScenario'],
            'places': basis.get('places', 2)}
    if basis.get('missingMonthWeight'):
        spec['missingMonthWeight'] = basis['missingMonthWeight']
    if basis.get('baseline'):
        spec['baseline'] = basis['baseline']
    try:
        checked, _ = compile_plan(spec, window, inputs)
    except AnalysisError:
        return None
    return {**spec, 'places': checked['places']}


def selected_quotas(spec, inputs):
    def fail(message):
        raise AnalysisError('ALLOCATION_EVIDENCE', message)

    period = annual_period(spec['annualPeriod'], inputs)
    if not period or period[4] != 'N':
        fail('年度额度使用来源里的年度数据时期。')
    dimension = spec['memberDimension']
    year_rows = [r for r in inputs if (r.get('dimensions') or {}).get('DATATIME') == period]
    quotas = select_facts(year_rows, {'MD_SCENE': spec['annualScenario']}, []) if year_rows else []
    if not quotas:
        fail('当前输入缺少所选年度及情景的分项额度。')
    labels = annual_member_names(quotas, dimension)
    quotas = [{**r, 'dimensionNames': {**(r.get('dimensionNames') or {}), dimension: labels[r['dimensions'][dimension]]}}
              for r in quotas if r['dimensions'].get(dimension) in labels]
    by_member = {}
    for name in spec['members']:
        matches = distinct_observations(select_facts(quotas, {dimension: name}, []))
        if len(matches) != 1 or matches[0].get('valueState') != 'PRESENT':
            fail(f'{name} 需要唯一且有值的年度分项额度。')
        fact = matches[0]
        code = fact['dimensions'][dimension]
        if code in by_member:
            fail(f'{code} 的年度额度被重复选择。')
        by_member[code] = fact
    return period, by_member


@allocation_decimal_context()
def compile_plan(spec, window, inputs):
    def fail(message):
        raise AnalysisError('ALLOCATION_EVIDENCE', message)
    period, by_member = selected_quotas(spec, inputs)
    if window.get('quotaYear') and period[:4] != window['quotaYear']:
        raise AnalysisError('ALLOCATION_EVIDENCE', '本轮分月须使用用户指定编制年度的预算额度。',
                            {'requiredInput': 'ANNUAL_QUOTAS', 'year': window['quotaYear']})
    dimension = spec['memberDimension']
    labels = annual_member_names(by_member.values(), dimension)
    history_members, share_members = history_bound_members(window, labels)
    from .allocation_evidence import missing_quota_members
    if missing := missing_quota_members(window, labels):
        raise AnalysisError('ALLOCATION_EVIDENCE', '需先取得用户点名分项各自的年度额度。',
                            {'requiredInput': 'ANNUAL_QUOTAS', 'memberNames': missing})
    places = allocation_places(by_member.values(), window, spec.get('places'))
    rules = {}
    for rule in spec.get('rules', []):
        rows = select_facts(list(by_member.values()), {dimension: rule['member']}, [])
        if len(rows) != 1 or rows[0]['dimensions'][dimension] in rules:
            fail('每条固定规则须对应一个已选分项，且只能指定一次。')
        if len(rule['weights']) != 12 or any(w < 0 for w in rule['weights']) or not sum(rule['weights']):
            fail('固定规则需要十二个月的非负份数，合计应大于零。')
        code = rows[0]['dimensions'][dimension]
        if code in share_members:
            # The dated source observations supply this named member's weights.
            continue
        rules[code] = {**rule, 'member': code}
    months = window['periods']
    method = allocation_method(window, spec)
    by_share = method == 'HISTORY_SHARE'
    if not by_share and window.get('guidedEqual'):
        for code in by_member:
            rules.setdefault(code, {'member': code, 'weights': [1] * 12})
    targets = [period[:4] + f'Y{m:04}' for m in range(1, 13)]
    members = []
    for code, quota in by_member.items():
        history, multipliers, estimate = {}, {}, False
        if by_share or code not in rules or code in history_members:
            rows = [r for r in inputs if (r.get('dimensions') or {}).get('DATATIME') in months
                    and history_coordinate(r) == history_coordinate(quota)]
            rows = history_records(rows, spec['historyScenario'])
            if by_share or actual_scene(spec['historyScenario'], rows):
                kind, weights, matched, empty = history_weights(code, quota, months, rows, window.get('emptyHistoryReads', ()), spec['historyScenario'])
                estimate = kind != 'ACTUAL_SHARES'
                if not estimate and (by_share or code not in rules):
                    month_weights(weights, targets, spec.get('missingMonthWeight'))
                history = {p: f['ref'] for p, f in matched.items()}
                history.update(dict.fromkeys(empty))
                multipliers = {p: str(weight_multiplier(f, quota)) for p, f in matched.items() if f['valueState'] == 'PRESENT'}
            else:
                if len(months) < 12 and spec.get('missingMonthWeight') != 'OBSERVED_MEAN':
                    fail('历史期未覆盖十二个月，请明确缺月权重。可选 OBSERVED_MEAN 使用该项已观察月份的均值。')
                for row in rows:
                    key = row['dimensions']['DATATIME']
                    if key in history or row.get('valueState') != 'PRESENT':
                        fail(f'{code} 在 {key} 需要唯一且有值的历史来源。')
                    history[key] = row['ref']
                    multipliers[key] = str(weight_multiplier(row, quota))
                if missing := [p for p in months if p not in history]:
                    fail(f'{code} 缺少历史月份来源：' + '、'.join(missing))
        members.append({'code': code, 'label': labels[code],
                        'quota': quota['ref'], 'history': history, 'multipliers': multipliers, 'rule': rules.get(code),
                        'estimate': estimate, 'unit': quota_unit(quota)})
    column_map = {m['code']: f'm{i}' for i, m in enumerate(members, 1)}
    basis = {'method': method, 'memberDimension': dimension, 'historyScenario': spec['historyScenario'],
             'places': places, 'output': 'monthly_plan', 'annualRefs': [m['quota'] for m in members],
             'columns': {'period': 'period', 'memberColumns': column_map}, 'rules': list(rules.values())}
    if spec.get('baseline'):
        basis['baseline'] = spec['baseline']
    if spec.get('missingMonthWeight'):
        basis['missingMonthWeight'] = spec['missingMonthWeight']
    title = '各分项逐月预算建议'
    if window.get('requiredMethods'):
        title = '按历史实际占比分月的方案' if by_share else '按业务安排分月的建议方案'
        if by_share and any(m['estimate'] for m in members):
            title = ('历史实际全零或为空时的 AI 分月建议' if all(m['estimate'] for m in members)
                     else '按历史实际占比分月，缺少可用占比的分项采用 AI 建议')
    header = f'members = {members!r}\ntargets = {targets!r}\ncolumn_map = {column_map!r}\nplaces = {places!r}\ntitle = {title!r}\n'
    return basis, header + PLAN_CODE


PLAN_CODE = """
facts = {r['ref']: r for r in inputs}
columns = [{'name': 'period', 'label': '数据时期', 'type': 'STRING'}]
rows = {p: {'period': p} for p in targets}
used = []
for member in members:
    quota = facts[member['quota']]
    used.append(quota['ref'])
    price = None
    rule = member['rule']
    used.extend(ref for ref in member['history'].values() if ref)
    if rule:
        weights = dict(zip(targets, (D(str(w)) for w in rule['weights'])))
        if rule.get('equalUnitPrice'):
            price = D(str(quota['value'])) / sum(weights.values())
    elif member['estimate']:
        weights = dict.fromkeys(targets, D(1))
    else:
        observed = {p[-4:]: D(str(facts[ref]['value'])) * D(member['multipliers'][p])
                    if p in member['multipliers'] else D(0) for p, ref in member['history'].items()}
        weights = {p: observed[p[-4:]] for p in targets if p[-4:] in observed}
        if len(weights) < len(targets):
            mean = sum(observed.values()) / len(observed)
            weights = {p: weights.get(p, mean) for p in targets}
    values = allocate_periods(quota['value'], weights, places=places, unit_price=price)
    key = column_map[member['code']]
    columns.append({'name': key, 'label': member['label'], 'type': 'DECIMAL_STRING', 'decimalPlaces': places,
                    'unit': member['unit']})
    for p in targets:
        rows[p][key] = str(values[p])
result = [{'kind': 'TABLE', 'name': 'monthly_plan', 'label': title, 'inputRefs': used,
           'columns': columns, 'rows': [{'values': rows[p]} for p in targets]}]
"""

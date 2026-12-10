"""Show the source months used by a verified allocation alongside the proposed amounts."""
from decimal import Decimal, ROUND_HALF_UP
import re

from .allocation_evidence import allocation_scenario, reference_scene, scene_at, allocation_decimal_context, declared_months, history_coordinate, history_records
from .budget_allocation import base_unit
from .formatting import grouped_value, unit_heading
from .models import AnalysisError
from .period_trends import axis_label


@allocation_decimal_context()
def historical_actuals(artifact):
    runs = {run['runRef']: run for run in artifact.get('pythonRuns', ()) if run.get('allocation')}
    grids = []
    for plan in artifact.get('derivedValues', ()):
        proof = plan.get('allocationEvidence') or {}
        run = runs.get(plan.get('pythonRunRef'))
        if not run or not proof.get('historyPositions') or not proof.get('historyPeriod'):
            continue
        basis = run['allocation']
        used = set(plan.get('inputRefs', ()))
        records = {r['ref']: r for r in run.get('inputRecords', ()) if r.get('ref') in used}
        periods = proof.get('historyPeriods')
        if not periods:
            try:
                periods = declared_months(proof['historyPeriod'], proof['historyPeriod'])['periods']
            except AnalysisError:
                continue
        dimension = basis['memberDimension']
        scene = reference_scene(proof, basis.get('historyScenario'))
        quotas = [records[ref] for ref in basis['annualRefs'] if ref in records]
        coordinates = {q['dimensions'][dimension]: history_coordinate(q, proof.get('historyDimensions')) for q in quotas}
        candidates = [r for r in records.values() if r.get('dimensions', {}).get('DATATIME') in periods
                      and coordinates.get(r['dimensions'].get(dimension)) == history_coordinate(r)]
        actuals = history_records(candidates, scene, used) if candidates else []
        fixed = {rule['member'] for rule in basis.get('rules', ())}
        share_requested = proof.get('requestedMethod', basis['method']) == 'HISTORY_SHARE'
        columns = []
        quota_refs = []
        for quota in quotas:
            member = quota['dimensions'][dimension]
            if member in fixed and not share_requested and member not in proof.get('verifiedHistoryMembers', ()):
                continue
            amounts = dict.fromkeys(proof.get('emptyHistorySources', {}).get(member, {}))
            unit, _ = base_unit(quota)
            for row in actuals:
                if row['dimensions'][dimension] != member:
                    continue
                period = row['dimensions']['DATATIME']
                if row['valueState'] == 'PRESENT':
                    unit, factor = base_unit(row, quota)
                    amounts[period] = Decimal(str(row['value'])) * factor
                elif row['valueState'] in ('NULL', 'NO_VALUE', 'NO_DATA'):
                    amounts[period] = None
            for period, balance in proof.get('forecastBalances', {}).get(member, {}).items():
                amounts[period] = Decimal(balance['baseValue'])
                unit = balance['unit']
            if not all(p in amounts for p in periods):
                continue
            columns.append((proof.get('memberNames', {}).get(member, member), unit, [amounts[p] for p in periods]))
            if (quota['dimensions'].get('MD_SCENE') == 'BUDGET'
                    or quota.get('dimensionNames', {}).get('MD_SCENE') in ('预算', '预算数', '预算值')):
                quota_refs.append(quota['ref'])
        if columns:
            # The historical series can use a different version from the quota.
            # Use its receipt labels, including for confirmed empty result sets.
            dimensions = {**quotas[0]['dimensions'], **(proof.get('historyDimensions') or {})}
            scope = {}
            for key, value in dimensions.items():
                if key in ('DATATIME', 'MD_SCENE', dimension):
                    continue
                observed = actuals or quotas
                if actuals and any(r['dimensions'].get(key) != value for r in actuals):
                    continue
                if not actuals and key not in (proof.get('historyDimensions') or {}) and any(q['dimensions'].get(key) != value for q in quotas):
                    continue
                label = next((r.get('dimensionNames', {}).get(key) for r in observed
                              if r['dimensions'].get(key) == value and r.get('dimensionNames', {}).get(key)), value)
                scope[key] = (value, label)
            sample = quotas[0]
            if all(q.get('bindingRef') == sample.get('bindingRef') for q in quotas) and sample.get('bindingRef'):
                scope['form'] = (sample['bindingRef'], sample.get('formName') or sample['bindingRef'])
            for year, scenario in dict.fromkeys((p[:4], allocation_scenario(scene_at(scene, p))) for p in periods):
                indices = [i for i, p in enumerate(periods) if p[:4] == year and allocation_scenario(scene_at(scene, p)) == scenario]
                dates = [periods[i] for i in indices]
                cells = {(proof.get('memberNames', {}).get(r['dimensions'][dimension], r['dimensions'][dimension]),
                          r['dimensions']['DATATIME']): r['ref'] for r in actuals if r['dimensions']['DATATIME'] in dates}
                labels = {r['dimensionNames']['MD_SCENE'] for r in actuals if r['dimensions']['DATATIME'] in dates
                          and (r.get('dimensionNames') or {}).get('MD_SCENE')}
                balances = {(proof.get('memberNames', {}).get(member, member), p):entry
                            for member, series in proof.get('forecastBalances', {}).items()
                            for p, entry in series.items() if p in dates}
                for coordinate in balances:
                    cells.pop(coordinate, None)  # The filed monthly receipt is empty.
                grids.append({'periods': dates, 'scenario': scenario, 'forecastBalances':balances,
                              'scenarioLabel': next(iter(labels)) if len(labels) == 1 else scenario, 'cellRefs': cells,
                              'cellUnits': {r['ref']: base_unit(r, quotas[0]) for r in actuals if r['dimensions']['DATATIME'] in dates},
                              'columns': [(label, unit, [values[i] for i in indices]) for label, unit, values in columns],
                              'quotaRefs': quota_refs, 'scope': scope, 'planRef': plan['derivedId']})
    return grids


def report_historical_actuals(service, artifact, baselines):
    """Include the input history of the exact allocation compared in this report."""
    from .allocation_evidence import comparable_scopes, report_values
    grids = historical_actuals(artifact)
    for plan in artifact.get('derivedValues', ()):
        pinned = baselines.get(plan.get('derivedId'))
        if not pinned:
            continue
        try:
            prior = service.store.get_analysis(service.owner, pinned['analysisRef'])
        except AnalysisError as error:
            if error.code == 'NOT_FOUND':
                continue
            raise
        output = next((v for v in report_values(prior) if v.get('derivedId') == pinned['outputRef']), None)
        prior_proof = (output or {}).get('allocationEvidence') or {}
        if not prior_proof.get('annualScopes') or not comparable_scopes(plan['allocationEvidence'], prior_proof, prior):
            continue
        for grid in historical_actuals({**prior, 'derivedValues': [output]}):
            grids.append({**grid, 'planRef': plan['derivedId']})
    return grids


@allocation_decimal_context()
def history_markdown(grid, display_unit=None, places=None, scope_labels=()):
    periods, columns = grid['periods'], grid['columns']
    def cell(value):
        return re.sub(r'([\\`*_\[\]{}<>#|])', r'\\\1', str(value).replace('\r', ' ').replace('\n', ' '))

    def presentation(unit):
        return display_unit if display_unit and base_unit({'unit': display_unit})[0] == unit else unit

    def amount(value, unit):
        if value is None:
            return '无数据'
        value /= base_unit({'unit': presentation(unit)})[1]
        if places is not None:
            value = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
        return grouped_value(format(value, 'f'))

    def line(values):
        return '| ' + ' | '.join(cell(v) for v in values) + ' |'

    caption = f"{periods[0][:4]} 年逐月{scene_caption(grid)}"
    if scope_labels:
        caption += '（' + '、'.join(cell(label) for label in scope_labels) + '）'
    headers = ['月份', *(unit_heading(name, presentation(unit)) for name, unit, _ in columns)]
    rows = [line(headers), line(['---'] * len(headers))]
    for index, period in enumerate(periods):
        rows.append(line([axis_label(period), *(amount(values[index], unit) for _, unit, values in columns)]))
    totals = ['—' if any(v is None for v in values) else amount(sum(values), unit) for _, unit, values in columns]
    rows.append(line(['期间合计', *totals]))
    result = '### ' + caption + '\n\n' + '\n'.join(rows)
    balances = grid.get('forecastBalances') or {}
    if balances:
        names = '、'.join(f'{name}（{axis_label(p)}）' for name, p in balances)
        result += '\n\n' + names + '的月预计未填。表中相应金额按全年预计扣除已结账实际和其他已填预计计算。'
    return result


def scene_caption(grid):
    code = grid.get('scenario', 'ACTUAL')
    return {'ACTUAL': '实际数', 'FORECAST': '预计数', 'BUDGET': '预算数'}.get(code, grid.get('scenarioLabel', code))


@allocation_decimal_context()
def missing_history_tables(grids, html, request='', bindings=()):
    from .allocation_display import _HEADER_UNIT, _ReportTables, _month, _number
    reader = _ReportTables(visible_only=True)
    reader.feed(html)
    reader.close()

    requested_units = set(re.findall(r'(?:以|用|按|单位(?:为|是|[：:]))\s*([万千亿]?元)(?=\s*(?:展示|显示|列示|表示|为单位|计量|[，。；,;]|$))', request))
    requested_unit = next(iter(requested_units)) if len(requested_units) == 1 else None
    precision = re.search(r'保留\s*([0-9一二两三四])\s*位小数', request)
    places = int(precision[1].translate(str.maketrans('一二两三四', '12234'))) if precision else None

    refs = {'{{' + b['key'] + '}}': b.get('valueRef') for b in bindings
            if isinstance(b, dict) and isinstance(b.get('key'), str) and b.get('field', 'value') == 'value'
            and not b.get('nodeRef') and not b.get('rowRef')}

    def identifies_scope(text, scope, other):
        for key, tokens in scope.items():
            alternatives = other.get(key, ())
            if alternatives and tokens[0] == alternatives[0]:
                continue
            ours, theirs = set(map(str, tokens)), set(map(str, alternatives))
            choices = sorted(ours | theirs, key=len, reverse=True)
            matches = set(re.findall('|'.join(re.escape(v) for v in choices if v), text))
            if matches & (ours - theirs) and not matches & (theirs - ours):
                return True
        return False

    member_names = {name for g in grids for name, _, _ in g['columns']}
    scene_names = {}
    for g in grids:
        scene = g.get('scenario', 'ACTUAL')
        names = {scene, scene_caption(g), g.get('scenarioLabel')}
        names.update({'ACTUAL': ('实际', '实际数', '实绩'), 'FORECAST': ('预计', '预计数'),
                      'BUDGET': ('预算', '预算数')}.get(scene, ()))
        scene_names.setdefault(scene, set()).update(n for n in names if n)

    def column_identity(header, title):
        text = _HEADER_UNIT.sub('', header).strip()
        if text in member_names:
            return text, None
        # Match whole business names. Delimiters separate the member and its scenario.
        words = [p.strip() for p in re.split(r'[（）()|/｜·]', text) if p.strip()]
        for member in member_names:
            for scene, names in scene_names.items():
                if any(words in ([member, n], [n, member]) for n in names):
                    return member, scene
        owners = [name for name in member_names if name in title]
        if len(owners) == 1:
            choices = [scene for scene, names in scene_names.items() if text in names]
            if len(choices) == 1:
                return owners[0], choices[0]
        return None, None

    def covers(grid, title, rows, competing_scopes, *, compare_values=False):
        if len(rows) < 2 or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
            return False
        periods = grid['periods']
        year = periods[0][:4]
        for oriented in (rows, list(zip(*rows))):
            headings = [title, *oriented[0], *(r[0] for r in oriented[1:])]
            labels = ' '.join(headings)
            years = set(re.findall(r'(?<!\d)((?:19|20)\d{2})\s*(?:年|Y00)', labels))
            source = grid.get('scenario', 'ACTUAL')
            described = title.strip()
            named = {code for code, caption in [('ACTUAL', '实际'), ('FORECAST', '预计'), ('BUDGET', '预算')]
                     if re.search(caption + r'(?:数|值|金额|发生额)|(?:^|年|逐月|月度)' + caption + r'$', described)}
            if years and years != {year}:
                continue
            identities = [column_identity(header, title) for header in oriented[0]]
            own_columns = any(scene == source for _, scene in identities)
            if named and source not in named and scene_caption(grid) not in described and not own_columns:
                bound_refs = set(grid.get('cellRefs', {}).values())
                if not compare_values and any(cell in refs and refs[cell] in bound_refs for row in oriented[1:] for cell in row):
                    raise AnalysisError('ALLOCATION_DISPLAY_MISMATCH', '历史金额的来源情景与表中标注的情景不一致。')
                continue
            if re.search(r'分摊方案|建议数|分月建议', described) and not (named or own_columns):
                continue
            # Generic headings are sufficient when year, member, units and values uniquely identify the source.
            peers_by_scene = [g for g in grids if g.get('scenario', 'ACTUAL') != source and
                              set(g['periods']).intersection(periods) and g.get('scope') == grid.get('scope')
                              and {c[0] for c in g['columns']}.intersection(c[0] for c in grid['columns'])]
            table_ambiguous = bool(peers_by_scene and named != {source} and scene_caption(grid) not in described)
            unbound_ambiguous = False
            scope = grid.get('scope', {})
            org = scope.get('MD_ORG')
            stated_orgs = re.findall(r'(?:组织机构|编制单位|核算单位)\s*[：:]\s*([^\s，,；;（()）|]+)', labels)
            if org and any(label not in org for label in stated_orgs):
                continue
            # Only compare amounts when the printed headings distinguish this
            # scope from every other applicable source for the same member.
            if any(not identifies_scope(labels, scope, peer) for peer in competing_scopes):
                continue
            dated = [(m, row) for row in oriented[1:] if (m := _month(row[0], year))]
            months = dict(dated)
            if not months or len(months) != len(dated):
                continue
            covered = True
            for name, unit, values in grid['columns']:
                indexes = [i for i, identity in enumerate(identities[1:], 1) if identity == (name, source)]
                if not indexes:
                    indexes = [i for i, identity in enumerate(identities[1:], 1) if identity == (name, None)]
                if len(indexes) != 1:
                    covered = False
                    continue
                col = indexes[0]
                ambiguous_scene = table_ambiguous and identities[col][1] is None
                label = _HEADER_UNIT.search(oriented[0][col]) or _HEADER_UNIT.search(title)
                shown_unit = label[1] if label else (requested_unit or unit)
                source_unit, factor = base_unit({'unit': shown_unit})
                if source_unit != unit:
                    covered = False
                    continue
                by_month = {int(p[5:]): value for p, value in zip(periods, values)}
                selected = set(months) & by_month.keys()
                checks = [(f'{m}月', months[m][col], by_month[m]) for m in sorted(selected)]
                # A combined table may have other scenarios in different months.
                outside = months.keys() - by_month.keys()
                if selected and all(months[m][col] in ('', '—', '无数据', '空值', '未填') for m in outside):
                    subtotal = None if any(by_month[m] is None for m in selected) else sum(by_month[m] for m in selected)
                    for label_row in oriented[1:]:
                        if label_row[0] in ('期间合计', '合计', '小计', '总计') or (len(selected) == 12 and label_row[0] in ('全年合计','年度合计')):
                            checks.append((label_row[0], label_row[col], subtotal))
                covered &= selected == by_month.keys()
                for coord, cell, expected in checks:
                    if cell in refs and coord.endswith('月'):
                        period = f'{year}Y{int(coord[:-1]):04d}'
                        ref = refs[cell]
                        if (ref != grid.get('cellRefs', {}).get((name, period))
                                or grid.get('cellUnits', {}).get(ref, (unit, 1)) != (source_unit, factor)):
                            if not compare_values and (identities[col][1] == source or named == {source}):
                                raise AnalysisError('ALLOCATION_DISPLAY_MISMATCH',
                                    f'{year}年{scene_caption(grid)}「{name}」{coord}绑定的来源与该列不一致。',
                                    {'coordinate': [year, name, coord], 'scenario': source, 'requiresSourceQuery': False})
                            covered = False
                        continue
                    if coord.endswith('月'):
                        unbound_ambiguous |= ambiguous_scene
                        if not years:
                            covered = False
                            continue
                    if expected is None and cell in ('', '—', '无数据', '空值', '未填'):
                        continue
                    shown = _number(cell.removesuffix(shown_unit).strip())
                    exact = expected / factor if expected is not None else None
                    if exact is not None and shown is not None:
                        digits = places
                        if digits is None and factor != 1:
                            digits = max(0, -shown.as_tuple().exponent)
                        if digits is not None:
                            exact = exact.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
                        if shown == exact:
                            continue
                    if compare_values or ambiguous_scene:
                        covered = False
                        continue
                    raise AnalysisError('ALLOCATION_DISPLAY_MISMATCH',
                        f'{year}年{scene_caption(grid)}「{name}」{coord}显示为“{cell}”，已核对的来源为 {exact if exact is not None else "无数据"} {shown_unit}。请修正该表格。',
                        {'path':'/document', 'valueRef':grid['planRef'], 'coordinate':[year, name, coord],
                         'expected':str(exact) if exact is not None else None,'shown':cell,'unit':shown_unit,'requiresSourceQuery':False})
            if covered:
                if unbound_ambiguous and not compare_values and any(
                    covers(peer, title, rows, (), compare_values=True) for peer in peers_by_scene):
                    continue
                return True
        return False

    result = []
    for grid in grids:
        scope = grid.get('scope', {})
        names = {col[0] for col in grid['columns']}
        peers = [other.get('scope', {}) for other in grids
                 if other.get('scope', {}) != scope and set(other['periods']).intersection(grid['periods'])
                 and any(col[0] in names for col in other['columns'])]
        coverage = [covers(grid, title, rows, peers) for title, rows in reader.tables]
        if any(coverage):
            continue
        labels = [name for key, (_, name) in scope.items() if any(peer.get(key) != scope[key] for peer in peers)]
        block = history_markdown(grid, requested_unit, places, labels)
        if block not in result:
            result.append(block)
    return result


def insert_history(markdown, grids, blocks):
    """Prefer a historical section or the selected plan figure, otherwise follow the introduction."""
    if not blocks:
        return markdown
    from .report_markdown import parser
    tokens = parser().parse(markdown, {})
    figures = {f"charts/{g['planRef']}.svg" for g in grids}
    years = {g['periods'][0][:4] for g in grids}
    intro = 0
    position = None
    for i, token in enumerate(tokens[:-1]):
        if not token.map or token.level != 0:
            continue
        inline = tokens[i + 1]
        if (token.type == 'heading_open' and len(years) == 1 and next(iter(years)) in inline.content
                and '实际' in inline.content):
            position = token.map[1]
            break
        if token.type == 'paragraph_open':
            if any(child.type == 'image' and child.attrGet('src') in figures for child in inline.children or ()):
                position = token.map[0]
                break
            if not intro:
                intro = token.map[1]
    lines = markdown.splitlines(keepends=True)
    at = position if position is not None else intro
    return '\n\n'.join(part for part in (''.join(lines[:at]).rstrip(), *blocks, ''.join(lines[at:]).lstrip('\r\n')) if part)

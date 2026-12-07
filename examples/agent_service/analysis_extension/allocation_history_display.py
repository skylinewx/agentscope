"""Show the source months used by a verified allocation alongside the proposed amounts."""
from decimal import Decimal, ROUND_HALF_UP
import re

from .allocation_evidence import actual_scene, allocation_decimal_context, declared_months, history_coordinate, history_records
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
        dimension, scene = basis['memberDimension'], basis['historyScenario']
        quotas = [records[ref] for ref in basis['annualRefs'] if ref in records]
        coordinates = {q['dimensions'][dimension]: history_coordinate(q) for q in quotas}
        candidates = [r for r in records.values() if r.get('dimensions', {}).get('DATATIME') in periods
                      and coordinates.get(r['dimensions'].get(dimension)) == history_coordinate(r)]
        actuals = history_records(candidates, scene, used) if candidates else []
        if not actual_scene(scene, actuals):
            continue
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
            if not all(p in amounts for p in periods):
                continue
            columns.append((proof.get('memberNames', {}).get(member, member), unit, [amounts[p] for p in periods]))
            if (quota['dimensions'].get('MD_SCENE') == 'BUDGET'
                    or quota.get('dimensionNames', {}).get('MD_SCENE') in ('预算', '预算数', '预算值')):
                quota_refs.append(quota['ref'])
        if columns:
            sample = quotas[0]
            scope = {key: (value, sample.get('dimensionNames', {}).get(key) or value)
                     for key, value in sample['dimensions'].items()
                     if key not in ('DATATIME', 'MD_SCENE', dimension)
                     and all(q['dimensions'].get(key) == value for q in quotas)}
            if all(q.get('bindingRef') == sample.get('bindingRef') for q in quotas) and sample.get('bindingRef'):
                scope['form'] = (sample['bindingRef'], sample.get('formName') or sample['bindingRef'])
            grids.append({'periods': periods, 'columns': columns, 'quotaRefs': quota_refs,
                          'scope': scope, 'planRef': plan['derivedId']})
    return grids


def report_historical_actuals(service, artifact, baselines):
    """Include the input history of the exact allocation compared in this report."""
    from .allocation_evidence import report_values, stored_quota_scopes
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
        if (not prior_proof.get('annualScopes') or stored_quota_scopes(prior_proof, prior)
                != stored_quota_scopes(plan['allocationEvidence'], artifact)):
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

    caption = f"{periods[0][:4]} 年逐月实际数"
    if scope_labels:
        caption += '（' + '、'.join(cell(label) for label in scope_labels) + '）'
    headers = ['月份', *(unit_heading(name, presentation(unit)) for name, unit, _ in columns)]
    rows = [line(headers), line(['---'] * len(headers))]
    for index, period in enumerate(periods):
        rows.append(line([axis_label(period), *(amount(values[index], unit) for _, unit, values in columns)]))
    totals = ['—' if any(v is None for v in values) else amount(sum(values), unit) for _, unit, values in columns]
    rows.append(line(['期间合计', *totals]))
    return '### ' + caption + '\n\n' + '\n'.join(rows)


@allocation_decimal_context()
def missing_history_tables(grids, html, request=''):
    from .allocation_display import _HEADER_UNIT, _ReportTables, _month, _number
    reader = _ReportTables(visible_only=True)
    reader.feed(html)
    reader.close()

    requested_units = set(re.findall(r'(?:以|用|按|单位(?:为|是|[：:]))\s*([万千亿]?元)(?=\s*(?:展示|显示|列示|表示|为单位|计量|[，。；,;]|$))', request))
    requested_unit = next(iter(requested_units)) if len(requested_units) == 1 else None
    precision = re.search(r'保留\s*([0-9一二两三四])\s*位小数', request)
    places = int(precision[1].translate(str.maketrans('一二两三四', '12234'))) if precision else None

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

    def covers(grid, title, rows, competing_scopes):
        if len(rows) < 2 or not rows[0] or any(len(row) != len(rows[0]) for row in rows):
            return False
        periods = grid['periods']
        year = periods[0][:4]
        for oriented in (rows, list(zip(*rows))):
            headings = [title, *oriented[0], *(r[0] for r in oriented[1:])]
            if (not any('实际' in h for h in headings)
                    or {y for h in headings for y in re.findall(r'(?<!\d)((?:19|20)\d{2})\s*年', h)} != {year}
                    or re.search(r'预算|建议|预测|预计|权重|占比', title.replace('预算执行', '执行'))):
                continue
            labels = ' '.join(headings)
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
                indexes = [i for i, h in enumerate(oriented[0][1:], 1) if _HEADER_UNIT.sub('', h).strip() == name]
                if len(indexes) != 1:
                    covered = False
                    continue
                col = indexes[0]
                label = _HEADER_UNIT.search(oriented[0][col]) or _HEADER_UNIT.search(title)
                shown_unit = label[1] if label else (requested_unit or unit)
                source_unit, factor = base_unit({'unit': shown_unit})
                if source_unit != unit:
                    covered = False
                    continue
                by_month = {int(p[5:]): value for p, value in zip(periods, values)}
                selected = set(months) & by_month.keys()
                checks = [(f'{m}月', months[m][col], by_month[m]) for m in sorted(selected)]
                if selected and selected == months.keys():
                    subtotal = None if any(by_month[m] is None for m in selected) else sum(by_month[m] for m in selected)
                    for label_row in oriented[1:]:
                        if label_row[0] in ('期间合计', '合计', '小计', '总计') or (len(selected) == 12 and label_row[0] in ('全年合计','年度合计')):
                            checks.append((label_row[0], label_row[col], subtotal))
                covered &= selected == by_month.keys()
                for coord, cell, expected in checks:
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
                    raise AnalysisError('ALLOCATION_DISPLAY_MISMATCH',
                        f'{year}年实际数「{name}」{coord}显示为“{cell}”，已核对的来源为 {exact if exact is not None else "无数据"} {shown_unit}。请修正该表格。',
                        {'path':'/document', 'valueRef':grid['planRef'], 'coordinate':[year, name, coord],
                         'expected':str(exact) if exact is not None else None,'shown':cell,'unit':shown_unit,'requiresSourceQuery':False})
            if covered:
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

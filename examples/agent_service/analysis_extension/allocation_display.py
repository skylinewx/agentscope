"""Check report tables against the selected business coordinates and approved monthly allocations."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html.parser import HTMLParser
import re

from .allocation_evidence import annual_member_names, annual_scope, plan_values
from .models import AnalysisError
from .period_trends import period_code


class _ReportTables(HTMLParser):
    def __init__(self, *, visible_only=False):
        super().__init__()
        self.visible_only = visible_only
        self.hidden_details = 0
        self.heading = self.caption = self.paragraph = self.text_tag = ''
        self.tables = []
        self.rows = self.cell = None

    def handle_starttag(self, tag, attrs):
        if self.visible_only and tag == 'details' and (self.hidden_details or 'open' not in dict(attrs)):
            self.hidden_details += 1
        if self.hidden_details:
            return
        if tag in ('h1', 'h2', 'h3', 'h4', 'figcaption', 'caption', 'p') and (tag == 'caption' or self.rows is None):
            self.text_tag = tag
            if tag.startswith('h'):
                self.heading = self.caption = ''
            elif tag == 'p':
                self.paragraph = self.caption = ''
            else:
                self.caption = ''
        elif tag == 'table':
            self.rows = []
        elif self.rows is not None and tag == 'tr':
            self.rows.append([])
        elif self.rows and tag in ('td', 'th'):
            self.cell = []

    def handle_data(self, text):
        if self.hidden_details:
            return
        if self.cell is not None:
            self.cell.append(text)
        elif self.text_tag.startswith('h'):
            self.heading += text
        elif self.text_tag == 'p':
            self.paragraph += text
        elif self.text_tag:
            self.caption += text

    def handle_endtag(self, tag):
        if self.hidden_details:
            if tag == 'details':
                self.hidden_details -= 1
            return
        if tag == self.text_tag:
            if (tag == 'p' and self.paragraph.rstrip().endswith(('：', ':'))
                    and re.search(r'差额|差异|变动|方案|预算|历史版|权重', self.paragraph)):
                self.caption = self.paragraph.strip()
            self.text_tag = ''
        elif tag in ('td', 'th') and self.cell is not None:
            self.rows[-1].append(''.join(self.cell).strip())
            self.cell = None
        elif tag == 'table' and self.rows is not None:
            if self.rows:
                self.tables.append((self.caption or self.heading, self.rows))
            self.rows = self.cell = None
            self.caption = ''
        elif tag == 'figure':
            self.caption = ''


_MONTH = re.compile(r'(?:(\d{4})年)?(0?[1-9]|1[0-2])月')
_TOTAL = re.compile(r'(?:年度|全年|月度|当月|各项|分项|月)?(?:合计|总计|小计|总额)')
_HEADER_UNIT = re.compile(r'\s*[（(]([万千亿]?元)[）)]\s*$')
_CHANGE = re.compile(r'差[异额别]|变动额|绝对变动|增减额')
_OLDER = r'(?:历史版|上一?版|旧版|原方案|第一版|方案一)'
_NEWER = r'(?:本版|新版|现版|调整版|业务调整版|等额版|第二版|方案二)'
_MINUS = r'\s*(?:减去?|[－−-])\s*'


def _month(label, year):
    value = re.sub(r'\s+', '', label)
    month = _MONTH.fullmatch(value)
    if month:
        return int(month[2]) if month[1] in (None, year) else None
    code = period_code(value)
    return int(code[5:]) if code and code.startswith(year + 'Y') else None


def shows_monthly_proposal(artifact, html):
    """Detect dated plan amounts in rendered output, including hand-written partial reports."""
    reader = _ReportTables()
    reader.feed(html)
    reader.close()
    for title, rows in reader.tables:
        if len(rows) < 2 or not rows[0]:
            continue
        labels = ' '.join([title, *rows[0]])
        is_plan = re.search(r'建议|分摊|拆分|分配|方案|预算', labels)
        if not is_plan or re.search(r'历史实际|逐月实际', title) and not re.search(r'建议|方案', labels):
            continue
        # A period can be a row coordinate or a column heading. Numeric amounts distinguish a table of instructions.
        axis = [*rows[0], *(row[0] for row in rows[1:] if row)]
        if (any(_MONTH.fullmatch(_HEADER_UNIT.sub('', label).strip()) or re.fullmatch(r'\d{4}Y\d{4}', label) for label in axis)
                and any(_number(cell) is not None for row in rows[1:] for cell in row[1:])):
            return True
    # Figures and report bindings can present a plan without an HTML amount table.
    return any(value.get('derivedId') and value['derivedId'] in html
               and re.search(r'建议|分摊|拆分|分配|方案', value.get('label') or '')
               and value.get('rows') for value in artifact.get('derivedValues', []))


def require_proposal_source(service, artifact, window, path):
    from .allocation_evidence import verified_current_plan, verified_plan
    from .allocation_material import publication_plan_guidance
    state = service.turn.state
    if verified_plan(artifact, window, state.get('allocationBaselines', [])):
        return
    if verified_current_plan(artifact, window):
        if artifact.get('partialReason') and artifact.get('unresolvedItems'):
            return
        raise AnalysisError('ALLOCATION_BASELINE_REQUIRED', '本版分月已核验。报告对照还需相同年度额度和分项的历史月表。',
                            {'path':path, 'requiredInput':'COMPARISON_BASELINE', 'currentPlanVerified':True,
                             'historyPeriod':window['comparisonHistoryPeriod']})
    guidance = publication_plan_guidance(service, artifact, window)
    raise AnalysisError('ALLOCATION_NOT_VERIFIED', guidance.get('next') or '报告列有分月建议金额。请用年度分项额度及对应的历史回执逐项核对月表。',
                        {'path':path, 'requiredInput':'ANNUAL_QUOTAS', **guidance})


def _number(text):
    try:
        value = Decimal(text.replace(',', '').replace('，', '').replace('−', '-').replace('－', '-'))
        return value if value.is_finite() else None
    except InvalidOperation:
        return None


def _coordinate_cells(rows, names, year, expected_months):
    """A complete month and member axis identifies a plan grid in either orientation."""
    if len(rows) < 2 or any(len(row) != len(rows[0]) for row in rows):
        return
    for oriented in (rows, list(zip(*rows))):
        labels = oriented[0][1:]
        months = {i: _month(label, year) for i, label in enumerate(labels, 1)}
        if {v for v in months.values() if v} != expected_months:
            continue
        rows_by_member = {names[r[0]]: r for r in oriented[1:] if r[0] in names}
        if not rows_by_member or set(rows_by_member) != set(names.values()):
            continue
        for row in oriented[1:]:
            member = names.get(row[0])
            if member is None and not _TOTAL.fullmatch(row[0]):
                continue
            for i, month in months.items():
                if month or _TOTAL.fullmatch(labels[i-1]):
                    yield member, month, row[i]
        return


def _source_names(artifact, proof, year):
    scopes = proof['annualScopes']
    labels = dict(proof.get('memberNames', {}))
    if any(labels.get(m, m) == m for m in scopes):
        # Older stored plans contain member codes. Match original quota receipts by verified source identity.
        by_scope = {value: m for m, value in scopes.items()}
        quotas = {}
        for group in [artifact.get('facts', []), *(r.get('inputRecords', []) for r in artifact.get('pythonRuns', []))]:
            for row in group:
                dims = row.get('dimensions') or {}
                if (str(dims.get('DATATIME', '')).startswith(year + 'N') and row.get('bindingRef')
                        and row.get('valueState') == 'PRESENT'):
                    try:
                        member = by_scope.get(annual_scope(row))
                    except (InvalidOperation, KeyError):
                        continue
                    if member:
                        quotas.setdefault(member, row)
        if len(quotas) == len(scopes):
            dimensions = set.intersection(*({k for k, v in row['dimensions'].items() if v == m}
                                             for m, row in quotas.items()))
            if len(dimensions) == 1:
                for m, name in annual_member_names(quotas.values(), dimensions.pop()).items():
                    if labels.get(m, m) == m:
                        labels[m] = name
    return {**{m: m for m in scopes}, **{label: m for m, label in labels.items() if label}}


def _first_mismatch(amounts, cells, names, *, cumulative=False):
    totals = {}
    for (member, period), value in amounts.items():
        month = int(period[5:])
        keys = [(member, month), (None, month)]
        if not cumulative or month == 12:
            keys.extend(((member, None), (None, None)))
        for key in keys:
            totals[key] = totals.get(key, 0) + value
    for member, month, shown in cells:
        if _number(shown) != totals[member, month]:
            return {'member': names.get(member, member) or '合计', 'period': f'{month} 月' if month else '全年',
                    'shown': shown, 'expected': str(totals[member, month])}
    return None


def _difference_direction(label):
    if re.search(_OLDER + _MINUS + _NEWER, label):
        return -1
    if re.search(_NEWER + _MINUS + _OLDER, label):
        return 1
    return None


def _running_amounts(monthly):
    totals = {}
    result = {}
    for (member, period), amount in sorted(monthly.items()):
        totals[member] = totals.get(member, 0) + amount
        result[member, period] = totals[member]
    return result


def _comparison_rows(rows, names, year, current, previous, title):
    """Check versioned monthly amounts, including a one-member table with an implicit member axis."""
    columns = {}
    patterns = {'previous': rf'(?:{_OLDER}|历史占比方案)',
                'current': rf'(?:{_NEWER}|业务版|新方案|等额方案)'}
    for field, pattern in patterns.items():
        positions = [i for i, label in enumerate(rows[0])
                     if re.fullmatch(pattern + r'(?:金额|建议数|预算数)?(?:\s*[·：:（(].*)?', label)
                     and not re.search(r'%|％|占比率|权重值|权重\s*$', label)]
        if len(positions) == 1:
            columns[field] = positions[0]
    if len(columns) != 2:
        return []
    difference_columns = {i: label for i, label in enumerate(rows[0])
                          if _CHANGE.search(label) and not re.search(r'全年|年度|率|%|％|月份', label)}
    directions = {_difference_direction(label) for label in difference_columns.values()} - {None}
    table_direction = _difference_direction(title) or (next(iter(directions)) if len(directions) == 1 else 1)
    monthly = {(member, period): amount - Decimal(previous[member][period])
               for (member, period), amount in current.items()}
    running = _running_amounts(monthly) if any('累计' in label for label in difference_columns.values()) else {}
    checked = []
    sole_member = set(names.values()) if not any(re.fullmatch(r'(?:费用|(?:费用)?(?:分项|科目|项目|成员))(?:名称)?', h)
                                                 for h in rows[0]) else set()
    for row in rows[1:]:
        members = {names[s] for s in row if s in names}
        if not members and len(sole_member) == 1:
            members = sole_member
        months = {_month(s, year) for s in row} - {None}
        if len(members) != 1 or len(months) != 1 or max(columns.values()) >= len(row):
            continue
        member, month = next(iter(members)), next(iter(months))
        period = f'{year}Y{month:04d}'
        for field, col in columns.items():
            expected = current[member, period] if field == 'current' else Decimal(previous[member][period])
            checked.append((member, month, row[col], expected))
        for col, label in difference_columns.items():
            if col >= len(row):
                continue
            change = (running if '累计' in label else monthly)[member, period]
            expected = abs(change) if '绝对' in label else change * (_difference_direction(label) or table_direction)
            checked.append((member, month, row[col], expected))
    return checked


def _source_qualifiers(tables):
    for _, rows in tables:
        if not rows:
            continue
        for col, header in enumerate(rows[0]):
            if header.strip().endswith(('来源', '出处', '取数口径')):
                for row in rows[1:]:
                    if col < len(row):
                        for part in re.split(r'[，,；;、。\n]', row[col]):
                            yield header, part.strip()


def _check_source_versions(facts, tables):
    """Check explicit source qualifiers only when every selected fact proves the same member."""
    from .budget_dimensions import dimension_labels
    qualifiers = list(_source_qualifiers(tables))
    if not qualifiers or not facts:
        return
    def coordinate(row, dimension):
        code = (row.get('dimensions') or {}).get(dimension)
        name = (row.get('dimensionNames') or {}).get(dimension)
        if isinstance(code, str) and isinstance(name, str) and code and name and name != code:
            return dimension_labels(context=row.get('formContext')).get(dimension), code, name
        return None
    for dimension in ('MD_STAGE', 'MD_MGRVER'):
        fixed = coordinate(facts[0], dimension)
        if not fixed or any(coordinate(row, dimension) != fixed for row in facts[1:]):
            continue
        label, code, name = fixed
        qualifier = re.compile(re.escape(label) +
            r'\s*(?:[：:=＝为是]\s*([\w-]+)|([\u3400-\u9fff]+版))')
        for header, part in qualifiers:
            match = qualifier.fullmatch(part)
            if not match:
                continue
            declared = match[1] or match[2]
            if declared in (name, code):
                continue
            raise AnalysisError('REPORT_SOURCE_COORDINATE_CONFLICT',
                f'来源栏把{label}写成了“{declared}”，所选数据的{label}是“{name}”。请修正这处取数说明。',
                {'path':'/document', 'column':header, 'dimension':dimension,
                 'code':code, 'sourceLabel':name, 'declared':declared})


def _check_forecast_proposals(forecast, tables, *, proposals=None):
    """Reconcile each displayed proposal with the open balance of the verified closing forecast."""
    from .budget_allocation import base_unit

    year = forecast['asOf'][:4]
    periods = {int(period[-2:]) for period in forecast['periods']}
    filed = {int(period[-2:]): Decimal(str(value)) for period, value in forecast['filed'].items()}
    missing = periods - filed.keys()
    balance = Decimal(str(forecast['value'])) - sum(filed.values())
    source_unit, source_factor = base_unit({'unit': forecast['unit']})
    verified = not missing

    for title, table in tables:
        if len(table) < 2 or not table[0] or any(len(row) != len(table[0]) for row in table):
            continue
        for rows in (table, list(zip(*table))):
            dated = [(month, row) for row in rows[1:] if (month := _month(row[0], year)) is not None]
            months = dict(dated)
            if len(months) != len(dated) or set(months) not in (periods, missing):
                continue
            for column, label in enumerate(rows[0][1:], 1):
                if re.fullmatch(r'(?:本期|数据|业务)?情景', label) and any(
                        row[column].strip() in ('推算值','计算值','倒算值','测算值','推算数','测算数') for row in months.values()):
                    raise AnalysisError('FORECAST_SCENARIO_MISMATCH','本期情景为预计数；差额计算可列在金额出处或计算方法中。',
                                        {'path':'/document','column':label,'requiresSourceQuery':False})
                if re.search(r'(?:表内|已填|已报).*预计|预计.*(?:表内|已填)', label):
                    unit_match = _HEADER_UNIT.search(label) or _HEADER_UNIT.search(title)
                    display_unit = unit_match[1] if unit_match else forecast['unit']
                    unit, factor = base_unit({'unit':display_unit})
                    if unit == source_unit:
                        for m, row in months.items():
                            cell = row[column].removesuffix(display_unit).strip()
                            value = _number(cell)
                            if m in filed:
                                if value is not None and value == (filed[m]*source_factor/factor).quantize(
                                        Decimal(1).scaleb(value.as_tuple().exponent), rounding=ROUND_HALF_UP):
                                    continue
                            elif value is None:
                                continue
                            raise AnalysisError('FORECAST_FILED_VALUE_MISMATCH', f'{m}月的表内预计与来源回执不同，请保留已填金额和空值。',
                                                {'month':m,'column':label,'path':'/document','requiresSourceQuery':False})
                if not missing:
                    continue
                if (not re.search(r'建议|分配|分摊|拆分', label)
                        or re.search(r'%|％|占比|权重|系数|比率|原因|依据|说明|差额|增减', label)):
                    continue
                unit_match = re.search(r'[（(]([^（）()]+)[）)]\s*$', label) or _HEADER_UNIT.search(title)
                display_unit = unit_match[1] if unit_match else forecast['unit']
                unit, factor = base_unit({'unit': display_unit})
                amounts = [_number(months[month][column].removesuffix(display_unit).strip()) for month in sorted(missing)]
                if unit != source_unit or any(value is None for value in amounts):
                    continue
                expected = balance * source_factor / factor
                quantum = min(Decimal(1).scaleb(value.as_tuple().exponent) for value in amounts)
                shown = sum(amounts)
                display_total = expected.quantize(quantum, rounding=ROUND_HALF_UP)
                if shown != display_total:
                    delta = display_total - shown
                    raise AnalysisError('FORECAST_ALLOCATION_TOTAL_MISMATCH',
                        f'未填月份的“{label}”合计 {shown} {display_unit}，可分配金额为 {expected} {display_unit}。'
                        f'请按所选权重处理 {delta:+f} {display_unit} 的差额，并同步更新分月明细、合计和正文。',
                        {'path': '/document', 'months': sorted(missing), 'column': label, 'unit': display_unit,
                         'expected': str(expected), 'shown': str(shown), 'difference': str(delta),
                         'requiresSourceQuery': False})
                verified = True
                if proposals is not None:
                    proposals.append({'label':label, 'unit':display_unit, 'months':sorted(missing),
                                      'amounts':amounts, 'total':shown})
    return verified


def forecast_excerpt(forecast, tables, markdown):
    """Keep the chat summary and any explicit equal-month claim tied to the displayed proposal."""
    proposals = []
    _check_forecast_proposals(forecast, tables, proposals=proposals)
    if not proposals:
        return ''
    parts = []
    for proposal in proposals:
        unit = proposal['unit']
        values = proposal['amounts']
        lines = [f'{month} 月 {amount:,.2f} {unit}' if amount.as_tuple().exponent >= -2 else f'{month} 月 {amount:,f} {unit}'
                 for month, amount in zip(proposal['months'], values)]
        parts.append(proposal['label'] + '，' + '、'.join(lines) + f'，合计 {proposal["total"]:,f} {unit}。')
    if len(proposals) == 1:
        content = markdown.replace('*', '')
        for claim in re.finditer(r'(?:均摊为每月|等额分摊为每月|每月(?:均为|均是|各为|都是))\s*([\d,]+(?:\.\d+)?)\s*([万千亿]?元)', content):
            amount = _number(claim[1])
            if claim[2] == unit and amount is not None and any(v != amount for v in values):
                raise AnalysisError('FORECAST_ALLOCATION_TEXT_MISMATCH',
                    '分月表已核对，概述中各月金额需与该表一致。' + parts[0],
                    {'path':'/document','shown':claim[0],'requiresSourceQuery':False})
    filed = forecast['filed']
    filed_line = ('表内已填预计为' + '、'.join(f'{int(period[-2:])} 月 {value} {forecast["unit"]}' for period, value in sorted(filed.items())) + '。'
                  if filed else '上述月份的表内预计均为空。')
    return '\n'.join([filed_line, *dict.fromkeys(parts)])


def verify_report_tables(artifact, html, *, find_matches=False, forecast=None):
    products = [v for v in artifact.get('derivedValues', []) if (v.get('allocationEvidence') or {}).get('columns')]
    check_versions = any(label in html for label in ('来源', '出处', '取数口径'))
    if not products and not check_versions and not forecast:
        return []
    reader = _ReportTables()
    reader.feed(html)
    reader.close()
    if forecast and not find_matches:
        _check_forecast_proposals(forecast, reader.tables)
    if check_versions and not find_matches:
        _check_source_versions(artifact.get('facts', ()), reader.tables)
    if not products:
        return []
    plans = []
    for table in products:
        proof = table['allocationEvidence']
        source = plan_values(table, proof['columns'], proof['annualScopes'])
        year = next(iter(source))[1][:4]
        plans.append((table, proof, source, year, _source_names(artifact, proof, year)))
    checked = []
    for title, rows in reader.tables:
        alternatives = []
        normalized = [[_HEADER_UNIT.sub('', value) if i == 0 or j == 0 else value
                       for j, value in enumerate(row)] for i, row in enumerate(rows)]
        display_units = set(re.findall(r'(?:[万千亿]?元)', title))
        for label in [*rows[0], *(r[0] for r in rows[1:] if r)]:
            if unit := _HEADER_UNIT.search(label):
                display_units.add(unit[1])
        for table, proof, source, year, names in plans:
            unit_columns = {c.get('unit') for c in table['columns'] if c.get('type') == 'DECIMAL_STRING' and c.get('unit')}
            if display_units and (unit_columns or {'元'}) != display_units:
                continue
            comparison = proof.get('comparison') or {}
            previous = comparison.get('previousAmounts')
            if previous:
                reported = _comparison_rows(normalized, names, year, source, previous, title)
                if reported:
                    mismatch = next(({'member':proof.get('memberNames', {}).get(m, m),'period':f'{p} 月',
                                      'shown':shown,'expected':str(expected)} for m,p,shown,expected in reported
                                     if _number(shown) != expected), None)
                    alternatives.append((table, mismatch))
                    if mismatch is None:
                        checked.append({'heading':title,'valueRef':table['derivedId'],'cells':len(reported)})
                        break
                    continue
            cells = list(_coordinate_cells(normalized, names, year, {int(period[5:]) for _, period in source}))
            if not cells:
                continue
            # Rows for a different fiscal year or an actual/weight series remain independent evidence.
            years = re.findall(r'(\d{4})\s*年', title)
            historical = re.search(r'历史版|上[一]?版|原方案', title)
            historical_weights = historical and re.search(r'(?:按|参照|参考|依据|基于)\s*\d{4}\s*年', title)
            if (years and year not in years and not historical_weights) or re.search(r'占比|权重|变动率|差异率|百分比', title):
                continue
            if not historical_weights and re.search(r'实际(?:数|额|支出|发生)|实际[（(]', title):
                continue
            difference = _CHANGE.search(title)
            cumulative = bool(difference and '累计' in title)
            candidates = [source]
            if difference or (historical and proof['method'] != 'HISTORY_SHARE'):
                if not previous or (difference and re.search(r'预实|实际', title)):
                    continue
                old = {(m, p): Decimal(amount) for m, monthly in previous.items() for p, amount in monthly.items()}
                if difference:
                    changes = {k: v - old[k] for k, v in source.items()}
                    if cumulative:
                        changes = _running_amounts(changes)
                    if '绝对值' in title or '绝对差额' in title:
                        candidates = [{k:abs(v) for k,v in changes.items()}]
                    elif re.search(_OLDER + _MINUS + _NEWER, title):
                        candidates = [{k:-v for k,v in changes.items()}]
                    elif re.search(_NEWER + _MINUS + _OLDER, title):
                        candidates = [changes]
                    else:
                        # An unspecified subtraction order must be consistent for the whole grid.
                        candidates = [changes, {k:-v for k,v in changes.items()}]
                else:
                    candidates = [old]
            elif not re.search(r'预算|建议|计划|方案|拆分|分[摊配]|历史版', title):
                continue
            labels = {code: label for label, code in names.items()}
            mismatches = [_first_mismatch(amounts, cells, labels, cumulative=cumulative) for amounts in candidates]
            mismatch = None if None in mismatches else mismatches[0]
            ref = table['derivedId']
            alternatives.append((table, mismatch))
            if mismatch is None:
                checked.append({'heading': title, 'valueRef': ref, 'cells': len(cells),
                                'completeMonthlyGrid': any(values is source and error is None
                                                           for values, error in zip(candidates, mismatches))})
                break
        else:
            if alternatives and not find_matches:
                table, mismatch = alternatives[0]
                ref = table['derivedId']
                comparison = table['allocationEvidence'].get('comparison') or {}
                help_data = {}
                if comparison.get('analysisRef') and comparison.get('outputRef'):
                    help_data = {'baselineRef': comparison['analysisRef'], 'baselineOutputRef': comparison['outputRef'],
                                 'largestChanges': [{**row, 'memberName': table['allocationEvidence'].get('memberNames', {}).get(row['member'],row['member'])}
                                                    for row in comparison['largestChanges'][:8]],
                                 'repairHint': '按本轮需要列出新版月表和两版最大差额即可。复用已核验月表，历史金额可从 baselineRef 的 baselineOutputRef 读取。'}
                raise AnalysisError('ALLOCATION_DISPLAY_MISMATCH',
                                    f"月表「{title}」中{mismatch['member']}的{mismatch['period']}列为 {mismatch['shown']}，"
                                    f"已核验的金额为 {mismatch['expected']}。请直接引用已核验月表，用同一版金额计算正文合计和差额。",
                                    {'path': '/document', 'valueRef': ref, 'coordinate': mismatch, 'requiresSourceQuery': False,
                                     'reportFigure': f'![各分项逐月预算建议](charts/{ref}.svg)', **help_data})
    return checked


def missing_plan_figures(artifact, html, figures):
    """Keep monthly amounts accessible if the authored report presents only selected items or totals."""
    supplied = {item['valueRef'] for item in verify_report_tables(artifact, html)
                if item.get('completeMonthlyGrid')}
    result = []
    for value in artifact.get('derivedValues', ()):
        proof = value.get('allocationEvidence') or {}
        ref = value.get('derivedId')
        if (not ref or value.get('operator') != 'PYTHON' or not value.get('rows')
                or not proof.get('columns') or not proof.get('annualScopes')):
            continue
        url = 'charts/' + ref + '.svg'
        if ref not in supplied and url not in figures:
            result.append('![' + ('历史占比分月明细' if proof.get('method') == 'HISTORY_SHARE' else '月度建议明细') + '](' + url + ')')
    return result

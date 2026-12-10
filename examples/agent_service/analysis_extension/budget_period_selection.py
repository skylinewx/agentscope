"""Validate calendar containment without equating task-opening time with cell time."""
import re


def calendar_order(order):
    """Only a period-axis ordering can be proved by dates instead of a value-ranking receipt."""
    match = re.fullmatch(
        r'(?:按(?:照)?)?(?:数据时期|时期|时间|日期|年月|月份?|季度|年度)(?:的)?'
        r'(先后(?:顺序)?|顺序|正序|升序|从早到晚|由早到晚|从旧到新|倒序|逆序|降序|从晚到早|由晚到早|从新到旧)(?:排列|排序)?',
        re.sub(r'\s+', '', order or ''))
    if not match:
        return None
    return 'DESC' if match[1] in ('倒序', '逆序', '降序', '从晚到早', '由晚到早', '从新到旧') else 'ASC'


def result_periods(data):
    from .period_trends import observed_period, period_code
    periods = []
    for result in data.get('resultSets', []):
        rows = result.get('rows') or []
        if rows:
            periods.extend(observed_period(row) for row in rows)
        else:
            selection = (result.get('context') or {}).get('dataPeriodSelection') or {}
            periods.extend(period_code(code) for code in selection.get('requestedPeriods', []))
    if any(period is None for period in periods) or len({period[4] for period in periods}) > 1:
        return None
    return periods


def delivery_order_verified(data, order):
    presentation = data.get('presentation') or {}
    direction = calendar_order(order)
    if presentation.get('valueOrder') or (order and not direction):
        if presentation.get('verified') is not True:
            return False
    if direction:
        periods = result_periods(data)
        return periods is not None and periods == sorted(periods, reverse=direction == 'DESC')
    return True


def annual_caption_year(text):
    match = re.fullmatch(r'\s*((?:(?:19|20)[0-9]{2}|[0-9]{2}))\s*年(?:度)?(?:\s*全年)?\s*', text or '')
    if not match:
        return None
    year = match[1]
    return int(year) + (2000 if len(year) == 2 else 0)


def source_period_text(caption, question):
    """Return the original period text, allowing spaces around complete numbers."""
    if not isinstance(caption, str) or not isinstance(question, str):
        return None
    parts = re.findall(r'[0-9]+|[^\s]', caption)
    if not parts:
        return None
    pattern = r'(?<![\d.])' if parts[0].isdigit() else ''
    for index, part in enumerate(parts):
        if index:
            pattern += r'\s+' if parts[index - 1].isdigit() and part.isdigit() else r'\s*'
        pattern += re.escape(part)
    if parts[-1].isdigit():
        pattern += r'(?!\d)'
    match = re.search(pattern, question)
    return match.group() if match else None


def literal_month_range(caption, question):
    """Convert an explicitly quoted, absolute month interval to its native range."""
    pattern = (r'(?<![\d.])(?P<year>(?:19|20)[0-9]{2}|[0-9]{2})\s*年\s*'
               r'(?P<start>[0-9]{1,2})\s*月?\s*[-—–至到~～]\s*(?P<end>[0-9]{1,2})\s*月')
    target = re.fullmatch(pattern, (caption or '').strip())
    if not target or not question:
        return None
    start, end = int(target['start']), int(target['end'])
    if not 1 <= start <= end <= 12:
        return None
    year = annual_caption_year(target['year'] + '年')
    for match in re.finditer(pattern, question):
        if match.groups() != target.groups():
            continue
        # A cumulative/as-of qualifier can change the meaning of both endpoints.
        clause_start = re.split(r'[，。；！？,;!?]', question[:match.start()])[-1]
        clause_end = re.split(r'[，。；！？,;!?]', question[match.end():])[0]
        if re.search(r'(?:截至|截止|累计|累計)\s*$', clause_start) or re.match(r'\s*(?:的\s*)?(?:累计|累計|为止)', clause_end):
            continue
        return {'kind': 'RANGE', 'start': {'type':'MONTH', 'year':year, 'period':start},
                'end': {'type':'MONTH', 'year':year, 'period':end}}
    return None


def literal_period(caption, question):
    """Accept an explicit calendar period used as a comparison coordinate."""
    if interval := literal_month_range(caption, question):
        return interval
    source = re.sub(r'\s+', '', question or '')
    text = re.sub(r'\s+', '', caption or '')
    match = re.fullmatch(r'((?:19|20)\d{2}|\d{2})年(?:(\d{1,2})月|第?([一二三四1-4])季度)', text)
    if not match:
        return None
    for occurrence in re.finditer(r'(?<![\d.])' + re.escape(text), source):
        if re.search(r'截至|截止|累计|累計', source[max(0, occurrence.start()-2):occurrence.start()]):
            continue
        if re.match(r'(?:的)?(?:累计|累計|为止)|[-—–至到~～]|\d|份?底', source[occurrence.end():]):
            continue
        point = {'year': annual_caption_year(match[1] + '年')}
        if match[2]:
            month = int(match[2])
            if not 1 <= month <= 12:
                return None
            point.update(type='MONTH', period=month)
        else:
            point.update(type='QUARTER', period=int(match[3].translate(str.maketrans('一二三四', '1234'))))
        return {'kind': 'PERIOD', 'start': point}
    return None


def detached_calendar_quote(caption, period, question):
    """Bind an explicitly named month, quarter or interval to its shared year."""
    parsed = literal_period(caption, caption)
    if not parsed:
        return None
    start = parsed['start']
    ytd = (period.get('kind') == 'YEAR_TO_DATE' and parsed['kind'] == 'RANGE'
           and start['period'] == 1 and period.get('end') == parsed['end'])
    if parsed != period and not ytd:
        return None
    years = {annual_caption_year(m.group()) for m in re.finditer(r'(?<![\d.])(?:[0-9]{4}|[0-9]{2})\s*年', question)}
    if years != {start['year']}:
        return None
    tail = re.split(r'年\s*', caption, maxsplit=1)[1]
    if parsed['kind'] == 'PERIOD' and start['type'] == 'MONTH':
        # An endpoint of a range or a closing date is not an isolated monthly value.
        for m in re.finditer(r'(?<![\d.])' + str(start['period']) + r'\s*月', question):
            if (not re.search(r'(?:截至|截止|累计|前|[-—–至到~～])\s*$', question[:m.start()])
                    and not re.match(r'\s*(?:[-—–至到~～]|份?底|末|为止|的?累计)', question[m.end():])):
                return m.group()
        return None
    return source_period_text(tail, question) or source_period_text(tail.removeprefix('第'), question)


def reconcile_period_bounds(period, caption, question):
    """Reconcile redundant or mistyped bounds only when they identify the user's quoted calendar."""
    kind = period.get('kind')
    start, end = period.get('start') or {}, period.get('end') or {}
    if not end or set(period) - {'kind', 'start', 'end'}:
        return period
    if kind == 'PERIOD' and start == end:
        return {'kind':'PERIOD', 'start':start}
    ytd = kind == 'YEAR_TO_DATE' and not start and end.get('type') == 'YEAR' and end.get('period')
    interval = kind == 'PERIOD' and start.get('type') == end.get('type') == 'MONTH'
    if not (ytd or interval) or (set(start) | set(end)) - {'type','year','period'}:
        return period
    year = end.get('year')
    if not year:
        return period
    qualified = caption if '年' in caption else f'{year}年{caption}'
    calendar = literal_period(qualified, qualified)
    if (not calendar or calendar['start']['year'] != year or
            not (literal_period(qualified, question) == calendar or detached_calendar_quote(qualified, calendar, question))):
        return period
    if ytd and calendar['kind'] == 'RANGE' and calendar['start']['period'] == 1 and calendar['end']['period'] == end.get('period'):
        return {'kind':'YEAR_TO_DATE', 'end':calendar['end']}
    if interval:
        if calendar == {'kind':'RANGE','start':start,'end':end}:
            return calendar
        point = calendar['start']
        if (point['type'] == 'QUARTER' and start.get('year') == year
                and (start.get('period'),end.get('period')) == (3*point['period']-2,3*point['period'])):
            return calendar
    return period


PERIOD_TYPES = {'YEAR': 'N', 'HALF_YEAR': 'H', 'QUARTER': 'J', 'MONTH': 'Y',
                'TEN_DAY': 'X', 'WEEK': 'Z', 'DAY': 'R'}


def type_code(value):
    return PERIOD_TYPES.get(value, value)


def bind_value_period(request, code):
    """Give a fresh lookup the single period declared on its own business objective."""
    from .period_trends import period_code
    from .models import AnalysisError

    scope = request.setdefault('scope', {})
    specified = scope.get('periodRequest')
    kind = next(name for name, letter in PERIOD_TYPES.items() if letter == code[4])
    point = {'type': kind, 'year': int(code[:4])}
    if kind != 'YEAR':
        point['period'] = int(code[5:])
    expected = {'kind': 'PERIOD', 'start': point}
    equivalents = [expected, {'kind': 'PERIOD', 'start': {**point, 'period': int(code[5:])}}]
    targets = (request.get('intentDraft') or {}).get('targets') or []
    other_dates = {parsed for t in targets if (parsed := period_code(t.get('periodText'))) and parsed != code}
    if (other_dates or (scope.get('periodCode') and scope['periodCode'] != code)
            or (specified and specified not in equivalents)):
        raise AnalysisError('OBJECTIVE_PERIOD_CONFLICT', '本次查询的时期与所选取值目标不同。请核对目标和时期。',
                            {'dataPeriod': code, 'expectedPeriodRequest': expected})
    if not specified and not scope.get('periodCode'):
        scope['periodRequest'] = expected


def bounds(code):
    if not isinstance(code, str) or not re.fullmatch(r'\d{4}[NJY]\d{4}', code):
        return None
    year, kind, number = int(code[:4]), code[4], int(code[5:])
    if year < 1000 or not 1 <= number <= {'N': 1, 'J': 4, 'Y': 12}[kind]:
        return None
    width = {'N': 12, 'J': 3, 'Y': 1}[kind]
    start = year * 12 + (number - 1) * width
    return start, start + width


def contains(parent, child):
    if parent == child:
        return parent is not None
    outer, inner = bounds(parent), bounds(child)
    return bool(outer and inner and outer[0] <= inner[0] and inner[1] <= outer[1])


def opening_matches(requested, opening):
    return contains(requested, opening) or contains(opening, requested)


def selected_period(context, row, scope, exact=False):
    if exact:
        return True  # The committed fact's full actual dimensions are checked by sourceSelection validation.
    evidence = context.get('dataPeriodSelection') or {}
    if not evidence:
        return row.get('dataPeriod') == context.get('period')
    if evidence.get('mode') != 'CONTAINED_PREFERRED_GRAIN' or evidence.get('preference') != ['N', 'J', 'Y']:
        return False
    requested = evidence.get('requestedPeriods', [])
    if scope.get('periodCode') and requested != [scope['periodCode']]:
        return False
    request = scope.get('periodRequest') or {}
    point = request.get('start') or {}
    # Absolute PERIOD points need no offset calculation. Preserve their exact requested
    # grain even when the task is opened at its containing annual period.
    if request.get('kind') == 'PERIOD' and point.get('year') is not None:
        code = type_code(point.get('type'))
        period = point.get('period', 1 if code == 'N' else None)
        if period is None or requested != [f"{point['year']:04d}{code}{period:04d}"]:
            return False
    actual = row.get('dataPeriod')
    return (actual == row.get('dimensions', {}).get('DATATIME')
            and any(contains(period, actual) for period in requested)
            and any(row.get('factId') in group.get('selectedFactIds', [])
                    and (group.get('requestedPeriod') in requested or evidence.get('requestedGrain')
                         and (any(contains(p, group.get('requestedPeriod')) for p in requested)
                              or any(contains(group.get('requestedPeriod'), p) and contains(p, actual) for p in requested)))
                    and actual in group.get('selectedPeriods', [])
                    and contains(group['requestedPeriod'], actual) for group in evidence.get('groups', [])))


def checked_period_groups(result):
    from decimal import Decimal
    from .models import AnalysisError
    proof = result.get('context', {}).get('dataPeriodSelection') or {}
    if not proof.get('requestedGrain'):
        return []
    rows = {r['factId']:r for r in result.get('rows', [])}
    def require(condition):
        if not condition:
            raise AnalysisError('BUDGET_QUERY_MISMATCH', '期间分组的金额、时期覆盖或来源与原始事实不一致。')
    def months(code):
        span = bounds(code)
        require(span)
        return set(range(*span))
    requested = set().union(*(months(p) for p in proof['requestedPeriods']))
    confirmed = []
    referenced = set()
    for group in proof.get('periodGroups', []):
        period, method = group['period'], group['method']
        require(bounds(period) and period[4] == proof['requestedGrain'])
        refs = group['sourceFactIds']
        require(len(set(refs)) == len(refs) and referenced.isdisjoint(refs) and all(ref in rows for ref in refs))
        referenced.update(refs)
        facts = [rows[ref] for ref in refs]
        dims = lambda value: {k:v for k,v in value.items() if k!='DATATIME'}
        require(all(dims(f['dimensions']) == dims(group['dimensions']) and f.get('measureCode') == group['measureCode']
                    and contains(period, f['dataPeriod']) for f in facts))
        expected = months(period) & requested
        observed = set()
        amounts = [f for f in facts if f.get('valueState')=='PRESENT']
        for fact in amounts:
            source = months(fact['dataPeriod'])
            require(source <= expected and (method not in ('SUM','NATIVE') or observed.isdisjoint(source)))
            observed.update(source)
        def codes(positions):
            return [f'{n // 12:04}Y{n % 12 + 1:04}' for n in sorted(positions)]
        empty, failed = set(), set()
        for fact in facts:
            span = months(fact['dataPeriod'])
            require(span <= expected)
            state = fact.get('valueState')
            if state in ('NULL', 'NO_DATA'):
                empty.update(span)
            elif state != 'PRESENT':
                failed.update(span)
        empty -= observed | failed
        unread = (expected - observed - empty) | failed
        require(set(group['missingPeriods']) == set(codes(expected - observed)))
        sources = [f['dataPeriod'] for f in amounts]
        if 'sourcePeriods' in group:
            require(group['sourcePeriods'] == sources)
        if method == 'NATIVE':
            require(len(facts)==len(amounts)==1 and facts[0]['dataPeriod']==period and group['value']==facts[0]['value'])
        elif method == 'SUM':
            require(group.get('ruleSource') and amounts and all(f.get('valueType')=='DECIMAL_STRING'
                    and f.get('unit')==group.get('unit') for f in amounts))
            require(sum(Decimal(f['value']) for f in amounts)==Decimal(group['value']))
        else:
            require(method == ('UNCONFIRMED' if amounts else 'NO_DATA') and group.get('value') is None)
        has_amount = method in ('SUM', 'NATIVE')
        amount_coverage = 'FULL_PERIOD' if has_amount and observed == months(period) else 'SUBTOTAL' if has_amount else 'NO_AMOUNT'
        read_complete = not unread and method != 'UNCONFIRMED'
        evidence = {'amountCoverage': amount_coverage, 'noDataPeriods': codes(empty), 'unreadPeriods': codes(unread)}
        if any(key in group for key in evidence):
            require(all(group.get(k) == v for k, v in evidence.items()))
            require(group['coverage'] == ('COMPLETE' if read_complete else 'PARTIAL'))
        else:
            require(group['coverage'] == ('COMPLETE' if amount_coverage == 'FULL_PERIOD' else 'PARTIAL'))
        confirmed.append(({**group, **evidence, 'sourcePeriods': sources, 'requestedReadComplete': read_complete}, facts))
    # Every retained application fact, including a confirmed empty month, belongs to its reported group.
    # A form may legitimately expose just one native quarter and supply no rows for the others.
    require(referenced == set(rows))
    return confirmed


def verified_partial_periods(receipt, *, require_completed_reads=False):
    """Match every period-only issue to its original group and check the underlying reads."""
    if receipt.get('status') != 'PARTIAL':
        return False
    data = receipt.get('data') or {}
    issues = data.get('unresolvedGroups') or []
    if (not issues or receipt.get('error') or receipt.get('resumeRef')
            or any(i.get('code') != 'PERIOD_GROUP_INCOMPLETE' for i in issues)):
        return False
    from .models import digest
    partial = set()
    for result in data.get('resultSets', []):
        groups = checked_period_groups(result)
        if not groups:
            return False
        originals = result['context']['dataPeriodSelection']['periodGroups']
        for original, (group, _) in zip(originals, groups):
            if require_completed_reads and not group['requestedReadComplete']:
                return False
            if original['coverage'] != 'COMPLETE':
                if not group['requestedReadComplete'] and (group['method'] != 'SUM' or not group['missingPeriods']):
                    return False
                partial.add(digest(original))
    return partial == {digest(issue.get('diagnostics')) for issue in issues}


def remove_repeated_period_condition(request):
    """Keep an explicit calendar coordinate out of the business-member search."""
    period = (request.get('scope') or {}).get('periodRequest') or {}
    if not period:
        return
    draft = request.get('intentDraft') or {}
    evidence = ' '.join(filter(None, (request.get('question'), request.get('contextText'))))
    def repeated(condition):
        caption = condition.get('text') or ''
        year = annual_caption_year(caption)
        if year and re.sub(r'\s+', '', caption) in re.sub(r'\s+', '', evidence):
            return period == {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': year}}
        return literal_period(caption, evidence) == period
    if draft.get('sharedConditions'):
        draft['sharedConditions'] = [c for c in draft['sharedConditions'] if not repeated(c)]

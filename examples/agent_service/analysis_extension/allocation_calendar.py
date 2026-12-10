"""Resolve semantic reference periods on the authorized budget source and retain its month codes."""
import re

from .models import AnalysisError, digest


def calendar_request(segment):
    if not isinstance(segment, dict) or not isinstance(segment.get('periodRequest'), dict):
        raise AnalysisError('ALLOCATION_PERIOD', '每段参考期间需有明确的 periodRequest。')
    request = dict(segment['periodRequest'])
    anchor = segment.get('anchorYear')
    if anchor is not None:
        reference = f'{anchor}N0001'
        if type(anchor) is not int or not 1000 <= anchor <= 9999 or request.get('referencePeriod', reference) != reference or request.get('referenceDate'):
            raise AnalysisError('ALLOCATION_PERIOD', '参考年度与已选的时期基准不一致。')
        request['referencePeriod'] = reference
    if any(point in request and not isinstance(request[point], dict) for point in ('start', 'end')):
        raise AnalysisError('ALLOCATION_PERIOD', '期间端点须使用预算应用的时期对象。')
    if any('yearOffset' in (request.get(point) or {}) for point in ('start', 'end')) and not (request.get('referencePeriod') or request.get('referenceDate')):
        raise AnalysisError('ALLOCATION_PERIOD', '相对年度请指定本次编制所用的参照年度或日期。')
    return request


def annual_request(year):
    return {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': int(year)}}


def material_months(request, receipts):
    """Identify a material read within calendars already returned by the application."""
    if not request:
        return ()
    exact = receipts.get(digest(request))
    if exact and exact.get('request') == request:
        return tuple(exact['periodCodes'])
    if set(request) - {'kind', 'start', 'end'}:
        return ()
    start = request.get('start') or {}
    end = request.get('end') or start
    kind = request.get('kind')
    if kind not in ('PERIOD', 'RANGE') or kind == 'PERIOD' and start != end:
        return ()
    if any(set(p) - {'type', 'year', 'period'} or type(p.get('year')) is not int for p in (start, end)):
        return ()
    known = [tuple(r['periodCodes']) for r in receipts.values() if r.get('periodCodes')]
    if start == end and start.get('type') == 'YEAR' and start.get('period', 1) == 1:
        prefix = str(start['year']) + 'Y'
        full = {codes for codes in known if len(codes) == 12 and all(c.startswith(prefix) for c in codes)}
        return full.pop() if len(full) == 1 else ()
    if any(p.get('type') != 'MONTH' or type(p.get('period')) is not int or not 1 <= p['period'] <= 12
           for p in (start, end)):
        return ()
    first, last = (f"{p['year']:04d}Y{p['period']:04d}" for p in (start, end))
    slices = {tuple(c for c in codes if first <= c <= last) for codes in known if first in codes and last in codes}
    return slices.pop() if len(slices) == 1 else ()


def resolved(request, receipts):
    receipt = (receipts or {}).get(digest(request))
    if not receipt or receipt.get('request') != request:
        raise AnalysisError('ALLOCATION_CALENDAR_REQUIRED', '此期间尚未取得预算应用的月度日历回执。', {'periodRequest': request})
    return receipt


def calendar_origin(service, turn, available):
    from .actions import source_identity
    selected = set(turn.state.get('selectedContextRefs') or ())
    refs = list(turn.state.get('queryCaptureRefs') or ())
    if not refs:
        refs = [ref for item in turn.state.get('businessContexts', ()) if item.get('contextRef') in selected
                for ref in item.get('captureRefs', ())]
    identities = set()
    for ref in dict.fromkeys(refs):
        saved = service.store.get_capture(service.owner, ref)
        if (saved.get('sourceAdapter') or {}).get('id') == 'budget-v2':
            identities.add(source_identity(saved))
    if not identities and len(available) == 1:
        return available[0]
    matches = [origin for origin in available if source_identity(origin) in identities]
    if len(matches) == 1 and len(identities) == 1:
        return matches[0]
    raise AnalysisError('QUERY_SOURCE_SELECTION', '请选定本轮编制所用的预算连接，再解析业务时期。')


async def read_calendar(service, turn, requests, cached=None, *, allow_reads=True):
    receipts = dict(cached or {})
    pending = {digest(request): request for request in requests if digest(request) not in receipts}
    if not pending:
        return receipts
    if not allow_reads or not service.calendar_reader or turn.state.get('executionPolicy', {}).get('sourceQueries') is False:
        raise AnalysisError('ALLOCATION_CALENDAR_REQUIRED', '需要从已授权的本体服务读取业务时期，当前没有可用的时期解析回执。')
    requests = list(pending.values())
    for offset in range(0, len(requests), 12):
        batch = requests[offset:offset + 12]
        capture, result = await service.calendar_reader(turn, batch)
        if service.turn is not turn:
            raise AnalysisError('TASK_TURN_CHANGED', '业务日历属于发起查询的用户轮。')
        items = result.get('periodResolutions')
        if (not capture or result.get('status') != 'SUCCEEDED' or result.get('action') != 'resolvePeriods'
                or not isinstance(items, list) or len(items) != len(batch)):
            raise AnalysisError('ALLOCATION_CALENDAR_RECEIPT', '预算应用返回的时期结果与请求数不一致。')
        for request, item in zip(batch, items):
            codes = item.get('periodCodes') if isinstance(item, dict) else None
            if (not isinstance(codes, list) or not codes or not all(isinstance(p, str) and re.fullmatch(r'\d{4}Y00(?:0[1-9]|1[0-2])', p) for p in codes)
                    or sorted(set(codes)) != codes or item.get('taskPeriodType') != 'Y'
                    or not item.get('resolutionId') or not item.get('ruleVersion')):
                raise AnalysisError('ALLOCATION_CALENDAR_RECEIPT', '预算应用的月度时期回执缺少可核对的期间或来源标识。')
            receipts[digest(request)] = {'request': request, 'periodCodes': list(codes), 'captureRef': capture,
                                         'resolutionId': item['resolutionId'], 'ruleVersion': item['ruleVersion']}
    return receipts


def legacy_requests(periods):
    """Translate a legacy selection to endpoint requests; only the service expands the endpoints."""
    ranges = []
    for period in sorted(set(periods)):
        year, month = int(period[:4]), int(period[5:])
        point = {'type': 'MONTH', 'year': year, 'period': month}
        if ranges and ranges[-1]['end']['year'] == year and ranges[-1]['end']['period'] + 1 == month:
            ranges[-1]['end'] = point
        else:
            ranges.append({'kind': 'RANGE', 'start': point, 'end': point})
    return ranges


async def confirm_legacy_window(service, turn, window, cached=None, *, allow_reads=True):
    requests = legacy_requests(window['periods'])
    quota = [annual_request(window['quotaYear'])] if window.get('quotaYear') else []
    receipts = await read_calendar(service, turn, [*requests, *quota], cached, allow_reads=allow_reads)
    months = sorted({p for request in requests for p in resolved(request, receipts)['periodCodes']})
    return {**window, 'periods': months, 'calendarReceipts': receipts}


def month_caption(periods):
    def name(p):
        return f'{p[:4]}年{int(p[5:])}月'
    return name(periods[0]) if len(periods) == 1 else name(periods[0]) + '—' + name(periods[-1])


def target_periods(window, year):
    receipts = window.get('calendarReceipts')
    if receipts is not None:
        months = resolved(annual_request(year), receipts)['periodCodes']
        if any(p[:4] != str(year) for p in months):
            raise AnalysisError('ALLOCATION_CALENDAR_RECEIPT', '目标月份与年度额度的期间不一致。')
        return months
    # Earlier published allocations used the twelve named budgeting months.
    return [f'{year}Y{m:04d}' for m in range(1, 13)]

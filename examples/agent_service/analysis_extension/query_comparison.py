"""Compile declared comparisons to normal budget reads and bind their actual receipts."""
from copy import deepcopy
from dataclasses import dataclass
import re

from .models import AnalysisError, digest

_STANDARD_SCENES = frozenset(('预算', '实际', '预计'))


@dataclass(frozen=True)
class ComparisonSource:
    capture_ref: str
    full_receipt: dict
    selected_receipt: dict
    result_indices: frozenset[int]


def comparison_reads(plan, matched):
    """Describe each operand using only the verified slice selected for that operand."""
    from .query_empty_result import empty_table_status
    result = []
    for item in plan['items']:
        label = '、'.join(filter(None, [*item.get('terms', []), item.get('mention'),
                                        item.get('periodText'), item.get('scenario')]))
        source = matched.get(item['id'])
        if source is None:
            result.append({'label': label, 'status': '尚无已核实回执'})
            continue
        data = source.selected_receipt['data']
        sets = data['resultSets']
        rows = [row for rs in sets for row in rs['rows']]
        empty = empty_table_status(data, rows)
        status = '已查完，来源为空' if empty else '已取得来源回执'
        forms = list(dict.fromkeys(rs['context']['formName'] for rs in sets if (rs.get('context') or {}).get('formName')))
        result.append({'label': label, 'status': status, 'rowCount': len(rows),
                       'forms': forms, 'captureRef': source.capture_ref})
    return result


def keeps_comparison_subject(previous, intent):
    """A form/task classification correction preserves the declared operands of this user turn."""
    if not isinstance(intent, dict):
        return False
    changes = {key for key, value in intent.items() if value != previous.get(key)}
    if not changes:
        return True
    if changes != {'form', 'task'}:
        return False
    return any(previous.get(old) and intent[old] is None and not previous.get(new)
               and intent[new] == previous[old] for old, new in (('task','form'), ('form','task')))


def calculation_quote(question, items, declared=None):
    """Keep an explicit calculation open after its source rows have arrived."""
    if declared is not None:
        if not isinstance(declared, str) or not declared.strip() or declared not in question:
            raise AnalysisError('INVALID_COMPARISON', 'calculationQuote 需要引用本轮要求另行运算的原话。')
        return declared
    # Older declarations describe only the source items. A difference can itself
    # be the name of a stored value; its occurrence as an item is no request to subtract.
    text = question
    for name in sorted({t for item in items for t in item.get('terms', []) if t}, key=len, reverse=True):
        text = text.replace(name, ' ' * len(name))
    pattern = r'(?:差额|差值)\s*(?:是|为|有)?\s*多少|(?:相差|差了?|高出|多了|少了)\s*多少|(?:算出|计算|给出|列出)\s*(?:两[期项者](?:的|之间的)?)?(?:差额|差值)'
    for match in re.finditer(pattern, text):
        if not re.search(r'(?:不用|无需|不要|不必|不需要)\s*(?:再|另行)?\s*$', text[:match.start()]):
            return question[match.start():match.end()]
    return None


def _period_quote(caption, question):
    from .budget_period_selection import annual_caption_year, source_period_text
    year = annual_caption_year(caption)
    if year:
        for match in re.finditer(r'(?<![\d.])(?:[0-9]{4}|[0-9]{2})\s*年(?!期)(?:度)?', question):
            if annual_caption_year(match.group()) == year:
                return match.group()
        return None
    literal = source_period_text(caption, question)
    if literal:
        return literal
    # A task can attach the sole explicitly stated year to a later month range.
    qualified = re.fullmatch(r'((?:\d{4}|\d{2})\s*年)\s*(\d{1,2}\s*月?\s*[-—–至到~～]\s*\d{1,2}\s*月)(累计|合计)?', caption or '')
    if qualified:
        years = {annual_caption_year(m.group()) for m in re.finditer(r'(?<!\d)(?:\d{4}|\d{2})\s*年', question)}
        if years == {annual_caption_year(qualified[1])}:
            span = source_period_text(qualified[2], question)
            if span and (not qualified[3] or re.search(re.escape(span) + r'\s*(?:实际|预计|预算)(?:数|值)?' + qualified[3], question)):
                return span
    return None


def _calendar_caption(caption, scene, question, material_codes=()):
    """Keep the source period separate from its scenario and reporting grain."""
    from .budget_period_selection import annual_caption_year, source_period_text
    if not caption or not _period_quote(caption, question):
        return caption
    calendar = caption
    if scene:
        stem = re.escape(scene.removesuffix('数'))
        calendar = re.sub(r'(?:的)?' + stem + r'(?:数|值)?(?:累计|合计)?$', '', calendar).strip()
        calendar = re.sub(r'^剩余(?=(?:第?[一二三四1-4]季度|[0-9]+月))', '', calendar)
    if material_codes:
        # An annual source may be presented month by month. Shorten its quote
        # only when the period service has confirmed every month of that year.
        span = re.sub(r'\s*(?:逐|按|每|分)\s*(?:月(?:份)?|季(?:度)?|年(?:度)?|周|日)$', '', calendar)
        if span == calendar and scene:
            # The registered scenario can introduce a description of the measure
            # after the annual date. A second calendar qualifier still needs resolution.
            prefix, marker, detail = calendar.partition(scene.removesuffix('数') or scene)
            if marker and not re.search(r'[0-9年月日周季旬]', detail):
                span = prefix.rstrip().removesuffix('的').rstrip()
        year = annual_caption_year(span)
        if span != calendar and year and tuple(material_codes) == tuple(f'{year}Y{m:04d}' for m in range(1, 13)):
            return source_period_text(span, question) or calendar
    return calendar or caption


def explicit_scene(question, scene):
    name = re.escape(scene)
    return bool(re.search(r'[“‘「『"\']' + name + r'[”’」』"\']|' + name + r'(?:数|值)?(?:情景|场景|方案|单元格)|'
                          r'(?:情景|场景|方案)\s*(?:为|用|选|是|=|：)?\s*' + name, question))


def _bind_operand_scene(operand, question, closing_forecast):
    """Keep an explicitly named scene, separating a calendar or an accumulation from a standard scene."""
    from .budget_period_selection import annual_caption_year, literal_period
    from .dimension_scopes import scenario_name
    scene = operand.get('scenario')
    quote = operand.get('scenarioQuote') or scene
    if not scene or not quote:
        return
    if quote not in question:
        caption = operand.get('periodText') or ''
        if quote != scene or not caption or not operand.get('periodRequest') or not scene.startswith(caption):
            return
        suffix = scene[len(caption):].removeprefix('的')
        if (scenario_name(suffix) not in _STANDARD_SCENES
                or not re.search(re.escape(caption) + r'\s*的\s*' + re.escape(suffix), question)
                or explicit_scene(question, caption + '的' + suffix)):
            return
    quoted, declared = scenario_name(quote), scenario_name(scene)
    if quoted in _STANDARD_SCENES and declared in _STANDARD_SCENES and quoted != declared:
        operand['scenario'] = quoted + '数'
        return
    period, caption = operand.get('periodRequest'), operand.get('periodText')
    if quote != scene or not period or not caption or explicit_scene(question, scene):
        return
    if scene.startswith(caption) and scene != caption:
        suffix = scenario_name(scene[len(caption):].strip().removeprefix('的'))
        if suffix in _STANDARD_SCENES:
            operand['scenario'] = suffix + '数'
            return
    qualified = re.fullmatch(r'(.+?)(?:的)?(预算|预计|实际)(?:数|值)?', scene)
    if qualified:
        calendar, standard = qualified.groups()
        point = period.get('start') or {}
        date_caption = _calendar_caption(caption, standard, question)
        same_year = (period.get('kind') == 'PERIOD' and point.get('type') == 'YEAR' and calendar == '全年'
                     and (caption == scene or annual_caption_year(date_caption) == point.get('year')))
        if calendar == caption or same_year or literal_period(calendar, question) == period:
            operand['scenario'] = standard + '数'
            if caption == scene:
                operand['periodText'] = calendar
        return
    if (closing_forecast and declared == '实际累计' and period.get('kind') in ('YEAR_TO_DATE', 'RANGE')
            and (period.get('end') or {}).get('type') == 'MONTH'):
        calendar = _calendar_caption(caption, scene, question)
        if re.search(re.escape(calendar) + r'\s*(?:的\s*)?' + re.escape(quote), question):
            operand['scenario'] = '实际数'
            operand['periodText'] = calendar


def _period_statistics(question, items, calculation=None):
    """Attribute an aggregate to the same period and scenario that the user named."""
    totals, cumulative = [], []
    for item in items:
        period = item.get('periodText')
        scene = (item.get('scenario') or '').removesuffix('数')
        if not scene or not period or not item.get('periodRequest'):
            continue
        stem = re.escape(period) + r'\s*(?:的\s*)?' + re.escape(scene) + r'(?:数|值)?\s*(?:的\s*)?'
        for found in re.finditer(stem + r'(累计|合计|总计|小计)(?!科目|情景|单元格)', question):
            operation = found[1]
            if operation == '累计':
                if item['periodRequest'].get('kind') in ('YEAR_TO_DATE', 'RANGE'):
                    cumulative.append(found.group())
            else:
                totals.append(operation)
        # A calculated result can refer to a different period from its inputs.
        # Keep its aggregation out of member discovery in each source query.
        if calculation:
            aggregate = (r'(?:年|季度|月份?)的?\s*' + re.escape(scene)
                         + r'(?:数|值)?的?\s*(合计|总计|小计)(?!科目|情景|单元格|行|项|列)')
            for found in re.finditer(aggregate, calculation):
                if not any(found[1] in name for name in item.get('terms', ())):
                    totals.append(found[1])
    presentation = {}
    if totals:
        presentation['statistics'] = '、'.join(dict.fromkeys(totals))
    if cumulative:
        presentation['periodAggregation'] = '、'.join(dict.fromkeys(cumulative))
    return presentation


def _metric_terms(result):
    names = set(result.get('resolvedTitleTerms') or ())
    for term in result.get('resolvedTerms', ()):
        axis = term.get('dimensionCode') or term.get('baseDataCode')
        if axis and axis not in ('MD_ORG','MD_SCENE','DATATIME','MD_CURRENCY','MD_STAGE','MD_MGRVER'):
            names.update(filter(None, (term.get('term'),term.get('label'))))
    return names


def _confirmed_form_captions(turn, specs, context=None):
    """Use the selected tables to recognize a model-written form/metric caption."""
    from .scope_changes import MEMBER_CAPTION_SEPARATORS, qualified_member_caption
    if not turn:
        return {}
    context = context or turn.state.get('followupContext') or {}
    if context.get('mode') == 'NEW':
        return {}
    question = turn.state['request']
    wanted = set()
    for spec in specs:
        terms = spec.get('terms') or []
        if len(terms) != 1 or any(k in spec for k in ('sourceRef','contextRef','sameAs')):
            continue
        caption = terms[0]
        if caption not in question and (any(separator in caption for separator in MEMBER_CAPTION_SEPARATORS)
                                        or any(ch.isspace() for ch in caption)):
            wanted.add(caption)
    if not wanted:
        return {}
    from .adapters.budget_v2 import receipt_from_capture
    from .query_lineage import selected_result_sets
    scope = turn.state.get('selectedResultScope') or {}
    if context.get('contextRefs'):
        chosen = set(context['contextRefs'])
        selections = [s for ctx in turn.state.get('businessContexts', []) if ctx.get('contextRef') in chosen
                      for s in (ctx.get('subjectScope') or {}).get('selections', [])]
    elif not scope.get('selections'):
        delivered = next((ctx for ctx in reversed(turn.state.get('businessContexts', [])) if ctx.get('kind') == 'DELIVERED'), {})
        selections = (delivered.get('subjectScope') or {}).get('selections', [])
    else:
        selections = scope['selections']
    matches = {caption: {} for caption in wanted}
    literal_members = set()
    for selection in selections:
        capture = turn.service.store.get_capture(turn.service.owner, selection['captureRef'])
        if capture.get('originalToolName') != 'execute_budget_query':
            continue
        for result in selected_result_sets(receipt_from_capture(capture), selection, successful_only=True):
            form = result.get('context', {}).get('formName')
            members = _metric_terms(result)
            literal_members.update(members)
            for caption in wanted:
                for member in members:
                    if qualified_member_caption(caption, form, member):
                        identity = (selection['captureRef'], result['resultSetId'], member)
                        matches[caption][identity] = (form, member, deepcopy(selection))
    return {caption: next(iter(entries.values())) for caption, entries in matches.items()
            if len(entries) == 1 and caption not in literal_members}


def check_scenario_operands(question, operands, target_scene, relation_quote):
    """A previous scene is a second operand only when this turn asks to use its value."""
    from .dimension_scopes import scenario_name
    if relation_quote and relation_quote not in question:
        raise AnalysisError('INVALID_COMPARISON', '比较关系须引用本轮原话。')
    if not question or not operands or any(not op.get('scenario') for op in operands):
        return
    coordinates = {digest({k:v for k,v in op.items() if k not in ('scenario','scenarioQuote','mention')}) for op in operands}
    scenes = {scenario_name(op['scenario']) for op in operands}
    if len(coordinates) != 1 or len(scenes) < 2:
        return
    cited = {scenario_name(op['scenario']) for op in operands if op.get('scenarioQuote')
             or scenario_name(op['scenario']) in question or op['scenario'] in question}
    if scenes == cited:
        return
    if len(cited) == 1 or scenario_name(target_scene) in scenes:
        raise AnalysisError('INVALID_COMPARISON', '只问新情景时，沿用已确认的表和指标，按单项目标取数。'
                            '用户明确比较两个情景时，在 scenarioQuote 引用各项原话；与上轮原值比较时，用 sourceRef 或 mention 引用已交付的回执。')


def make_plan(turn, declaration, *, target_scene=None, target_metric=None, context=None):
    from .history_references import bind
    from .budget_period_selection import annual_caption_year, detached_calendar_quote, literal_period, reconcile_period_bounds
    items = []
    shared = list(dict.fromkeys(t[1:-1] if t.startswith('《') and t.endswith('》') else t
                                for t in declaration.get('shared', [])))
    shared_periods = {}
    calendar_group = None
    if turn:
        # The year and the presentation grain can occur apart in the question.
        # Neither is a member-search term (e.g. “按季度…2026年…”).
        question = turn.state['request']
        for pattern, grain in ((r'季度', '季度'), (r'月份?', '月份')):
            marker = r'(?:按(?:照)?|各(?:个)?|每(?:个)?)\s*' + pattern
            if re.search(marker, question) and not re.search(r'(?:不要|不用|不必|无需|不)\s*' + marker, question):
                if calendar_group is not None:
                    calendar_group = None
                    break
                calendar_group = grain
        for term in list(shared):
            match = re.fullmatch(r'(?:(\d{2,4}\s*年)\s*)?(?:按|各|每)(季度|月份|月)(?:列出|列示|展示|分组|汇总)?', term)
            if not match or not re.search(r'(?:按|各|每)' + match[2], question):
                continue
            caption = match[1]
            if caption and not _period_quote(caption, question):
                continue
            grain = '月份' if match[2] in ('月份', '月') else '季度'
            if calendar_group and calendar_group != grain:
                raise AnalysisError('INVALID_COMPARISON_PERIOD', '同一比较需要明确其分组粒度。')
            calendar_group = grain
            shared.remove(term)
            if caption and caption not in shared:
                shared.append(caption)
        for term in shared:
            year = annual_caption_year(term)
            period = ({'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': year}}
                      if year and _period_quote(term, turn.state['request']) else literal_period(term, turn.state['request']))
            if period:
                shared_periods[term] = period
    common_period = None
    if len({digest(p) for p in shared_periods.values()}) == 1 and all(item.get('terms') and not any(item.get(k) for k in
            ('sourceRef','contextRef','sameAs','mention','periodRequest','periodText')) for item in declaration['items']):
        common_period = next(iter(shared_periods.values()))
        shared = [term for term in shared if term not in shared_periods]
    linked = []
    periods = {s['periodText'] for s in declaration['items'] if s.get('terms') and s.get('periodText')}
    qualified = _confirmed_form_captions(turn, declaration['items'], context)
    question = turn.state.get('request', '') if turn else ''
    relation_quote = declaration.get('relationQuote') or declaration.get('calculationQuote')
    from .forecast_delivery import closing_calendar, closing_request
    operands = deepcopy(declaration['items'])
    closing = closing_request(question, calculation_quote=declaration.get('calculationQuote'))
    if not closing and relation_quote and relation_quote in question:
        # A relation can identify the outstanding forecast without requesting a separate calculation.
        related = closing_request(question, calculation_quote=relation_quote)
        if related and related.group().startswith(('剩余', '余下', '剩下')):
            closing = related
    for operand in operands:
        period, caption = operand.get('periodRequest'), operand.get('periodText')
        if caption and not period and (cutoff := closing_calendar({'request': question})):
            candidate = literal_period(caption, caption)
            quoted = (detached_calendar_quote(caption, candidate, question) if candidate and
                      candidate['kind'] == 'PERIOD' and candidate['start']['type'] == 'QUARTER'
                      and candidate['start']['year'] == cutoff[0]
                      and 3 * (candidate['start']['period'] - 1) >= cutoff[1] else None)
            if quoted:
                operand['periodText'] = caption = quoted
                operand['periodRequest'] = period = candidate
        if period and caption and question:
            calendar = _calendar_caption(caption, operand.get('scenario'), question)
            operand['periodRequest'] = reconcile_period_bounds(period, calendar, question)
        _bind_operand_scene(operand, question, closing)
    check_scenario_operands(question, operands, target_scene, relation_quote)
    for index, item in enumerate(operands, 1):
        scene_quote = item.pop('scenarioQuote', None)
        if scene_quote and (not item.get('scenario') or scene_quote not in question):
            raise AnalysisError('INVALID_COMPARISON', '情景依据须为本轮原话，并对应本项的目标情景。')
        # A comparison may share one compound business name across different
        # coordinates. Keep its original spelling for native member discovery.
        terms = item.get('terms', [])
        if (target_metric in shared and len(terms) == 1 and terms[0] not in question
                and not any(key in item for key in ('sourceRef', 'contextRef', 'sameAs'))):
            # Both names were declared independently. The other literal is already in the shared conditions.
            parts = terms[0].split()
            if len(parts) == 2 and target_metric in parts and all(part in shared and part in question for part in parts):
                item['terms'] = terms = [target_metric]
        if len(terms) == 1 and terms[0] in qualified:
            form, member, selection = qualified[terms[0]]
            if item.get('form') in (None, form):
                item['form'], item['terms'] = form, [member]
                if form not in question:
                    item['formSelection'] = selection
                terms = item['terms']
        if turn and len(terms) == 1 and item.get('scenario'):
            scene = item['scenario'].removesuffix('数')
            named = [term for term in shared if term in turn.state['request']
                     and terms[0] in (term + scene, term + scene + '数')]
            if len(named) == 1:
                item['terms'] = terms = named
        if len(terms) > 1 and turn and not any(k in item for k in ('sourceRef', 'contextRef', 'sameAs')):
            joiner = r'\s*(?:以及|及|与|和)\s*'
            compounds = [phrase for phrase in shared if phrase in turn.state['request']
                         and re.fullmatch(joiner.join(map(re.escape, terms)), phrase)]
            if len(compounds) == 1:
                item['terms'] = compounds
        if common_period:
            item['periodRequest'] = common_period
            item['periodText'] = _period_quote(next(iter(shared_periods)), turn.state['request'])
        period = item.get('periodRequest')
        caption = item.get('periodText')
        if period and not caption and terms and not any(item.get(k) for k in ('sourceRef', 'contextRef', 'sameAs')):
            # A shared literal and a structured coordinate on this operand are two
            # representations of the same date. Send the original words with it.
            shared_quote = next((term for term, coordinate in shared_periods.items() if coordinate == period), None)
            if shared_quote:
                item['periodText'] = caption = _period_quote(shared_quote, question)
        if period and turn and caption:
            item['periodText'] = caption = _calendar_caption(caption, item.get('scenario'), turn.state['request'])
            if not _period_quote(caption, question):
                item['periodText'] = caption = detached_calendar_quote(caption, period, question) or caption
        if turn and caption:
            grouped = re.fullmatch(r'(\d{2,4}\s*年)\s*(?:各|每|按)(季度|月份|月)', caption)
            if grouped and re.search(r'(?:按|各|每)' + grouped[2], turn.state['request']):
                year_quote = _period_quote(grouped[1], turn.state['request'])
                grain = '季度' if grouped[2] == '季度' else '月份'
                expected = {'kind':'PERIOD', 'start':{'type':'YEAR','year':annual_caption_year(grouped[1])}}
                if year_quote and (not period or period == expected) and calendar_group in (None, grain):
                    calendar_group = grain
                    item['periodRequest'] = period = expected
                    item['periodText'] = caption = year_quote
        if not period and caption and turn:
            period = literal_period(caption, turn.state.get('request'))
            if period:
                item['periodRequest'] = period
        if len(periods) > 1 and item.get('terms') and caption:
            year = annual_caption_year(caption)
            question = turn.state['request'] if turn else ''
            quote = _period_quote(caption, question)
            if question and not quote:
                raise AnalysisError('INVALID_COMPARISON_PERIOD',
                    f'第{index}项的 periodText“{caption}”需要对应用户原话，如“去年同期”。'
                    '逐月比较可为每个情景登记一次，用原文整段期间作 periodText，periodRequest 用 RANGE。'
                    '单期年份单独填 periodRequest，例如 {"kind":"PERIOD","start":{"type":"YEAR","year":2024}}。'
                    + (f'本问按{calendar_group}分组。相同年度只需为各比较对象声明一项，periodText 引用问题中的年度。'
                       if calendar_group else ''))
            if quote:
                item['periodText'] = quote
            if not period and not year:
                raise AnalysisError('INVALID_COMPARISON_PERIOD',
                    f'第{index}项时期“{caption}”需要 periodRequest。填 kind 和 start；单期年度例 '
                    '{"kind":"PERIOD","start":{"type":"YEAR","year":2024}}，年份按本问填写。保留各项及原文 periodText。')
        if period and 'type' in period and not set(period) - {'type', 'year', 'period', 'offset', 'yearOffset', 'date'}:
            # A single native period point has exactly one envelope. Bounds still go through native validation.
            item['periodRequest'] = {'kind': 'PERIOD', 'start': period}
        if item.get('periodRequest') and item.get('terms') and caption and turn:
            def just_period(phrase):
                compact = re.sub(r'\s+', '', phrase)
                return (compact == re.sub(r'\s+', '', caption)
                        or re.fullmatch(r'(?:\d{2,4}年)?第?[一二三四1-4]季度',compact))
            if all(just_period(phrase) for phrase in item['terms']):
                metric = (turn.state.get('previousQueryIntent') or {}).get('metric')
                if not metric or metric not in shared:
                    raise AnalysisError('INVALID_COMPARISON_TARGET',
                        '时期已通过 periodRequest 指定。每一项 terms 复用要比较的完整指标或科目名，或选择原结果 sourceRef。')
                item['terms'] = [metric]
        if 'sameAs' in item:
            n = item['sameAs']
            repeated_terms = item.pop('terms', ())
            quote = item.pop('mention', None)
            if quote and quote not in turn.state['request']:
                raise AnalysisError('INVALID_COMPARISON', 'sameAs 已指定沿用的来源。省略 mention，或只填本轮原话。')
            allowed_changes = ('periodText', 'periodRequest', 'scenario', 'dimensions')
            if (type(n) is not int or not 1 <= n < index or set(item) - {'sameAs', *allowed_changes}
                    or not any(item.get(k) for k in ('periodRequest', 'scenario', 'dimensions'))):
                raise AnalysisError('INVALID_COMPARISON', 'sameAs 指向前面已选来源的项，并填写本项变化的机构等维度、时期或情景。')
            previous = items[n-1]
            anchor = previous.get('sourceRef') or previous.get('membersRef') or previous.get('coordinateSourceRef')
            if not anchor:
                raise AnalysisError('INVALID_COMPARISON', 'sameAs 需要前一项已绑定业务来源。独立取数可在每项填写同一指标和各自的条件。')
            if not previous.get('sourceRef'):
                # A sibling reuses the previous lookup's effective coordinates. Its original
                # receipt identifies the business member, while each new value is read afresh.
                inherited = {k: deepcopy(previous[k]) for k in allowed_changes if k in previous}
                if 'periodRequest' in item:
                    inherited.pop('periodText', None)
                if 'dimensions' in item:
                    from .dimension_scopes import concept
                    changed_axes = {concept(hint) for hint in item['dimensions']}
                    carried_axes = {k:v for k,v in inherited.get('dimensions', {}).items() if concept(k) not in changed_axes}
                    item['dimensions'] = {**carried_axes, **item['dimensions']}
                item = {**inherited, **item}
            _, _, source_result = _source_result(turn, anchor)
            _reuse_observed_period(item, source_result, question)
            item.update(_requery_conditions(turn, anchor, item, shared))
            if repeated_terms:
                _, _, original = _source_result(turn, anchor)
                _check_source_terms(original, repeated_terms, item.get('scenario'))
            linked.append([n, index])
        elif item.get('terms') and not ('sourceRef' in item or 'contextRef' in item):
            # A literal quote of this target is also valid evidence for a fresh lookup.
            # It contributes no additional condition or identity to the budget request.
            quote = item.pop('mention', None)
            if quote and (quote not in turn.state['request'] or not any(t in quote for t in item['terms'])):
                raise AnalysisError('INVALID_COMPARISON', '新查询项只需 terms。附带的 mention 应为本轮原话且包含这项的业务词；要沿用旧数值，请单列历史来源。')
        elif 'sourceRef' in item or 'mention' in item or 'contextRef' in item:
            reference_keys = ('mention', 'sourceRef', 'contextRef')
            repeated_terms = item.pop('terms', ())
            if set(item) - {*reference_keys, 'scenario', 'periodText', 'periodRequest', 'dimensions'} or not any(item.get(k) for k in reference_keys):
                raise AnalysisError('INVALID_COMPARISON', '沿用同一指标可填写 sourceRef 或本轮指代原话，并指定新时期、情景。更换指标请单列 terms。')
            if caption and not item.get('periodRequest'):
                year = annual_caption_year(caption)
                if not year or not _period_quote(caption, turn.state['request']):
                    raise AnalysisError('INVALID_COMPARISON_PERIOD', '给这项来源指定已解析的 periodRequest 并保留原文 periodText。')
                item['periodRequest'] = {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': year}}
            if (item.get('sourceRef') or item.get('contextRef')) and not item.get('mention'):
                item['mention'] = turn.state['request']
            elif item.get('sourceRef') and item['mention'] not in turn.state['request']:
                raise AnalysisError('INVALID_HISTORY_REFERENCE', '已选择具体来源，只填 sourceRef 即可。附带 mention 时使用本轮原话。')
            changed = bool(item.get('periodRequest') or item.get('scenario') or item.get('dimensions'))
            reference, = bind(turn, [{'use': 'MEMBERS' if changed else 'FACTS',
                                      **{key: item[key] for key in reference_keys if key in item}}])
            if repeated_terms or changed:
                captured, selection, original = _source_result(turn, reference['sourceRef'])
                _check_source_terms(original, repeated_terms, item.get('scenario'))
                _reuse_observed_period(item, original, question)
                changed = bool(item.get('periodRequest') or item.get('scenario') or item.get('dimensions'))
                if (item.get('scenario') in _source_scene_names(original)
                        and not (item.get('periodRequest') or item.get('dimensions'))):
                    item.pop('scenario')
                    changed = False
                elif changed and _repeats_source_point(captured, selection, original, item):
                    changed = False
            if changed:
                item.pop('sourceRef', None)
                item.update(_requery_conditions(turn, reference['sourceRef'], item, shared))
            else:
                item['sourceRef'] = reference['sourceRef']
            if reference.get('contextRef'):
                item['contextRef'] = reference['contextRef']
        else:
            raise AnalysisError('INVALID_COMPARISON', '查询项填写该项业务原词 terms。')
        # Physical tools may reuse t1. A comparison item is identified by its own declaration.
        item['id'] = 'cmp' + str(index) + '_' + digest([shared, item])[:10]
        items.append(item)
    all_items = set(range(1, len(items) + 1))
    paired = {i for pair in linked for i in pair} == all_items
    groups = declaration.get('groups', linked if paired else [list(range(1, len(items) + 1))])
    if turn and not declaration.get('groups'):
        counterparts = _check_prior_item_coverage(turn, items, declaration.get('priorScope'))
        if counterparts:
            groups = []
            for index, source_ref in enumerate(counterparts, 1):
                original = {'id': 'cmp_fact_' + digest(source_ref)[:16], 'sourceRef': source_ref}
                items.append(original)
                groups.append([len(items), index])
    if (len(items) < 2 or not groups or any(len(g) < 2 or len(set(g)) != len(g) for g in groups)
            or {i for group in groups for i in group} != set(range(1, len(items) + 1))):
        raise AnalysisError('INVALID_COMPARISON', 'groups 用从 1 起的项序号，每组至少两项，并覆盖全部项。全部一起比较时省略 groups。')
    if turn and declaration.get('groups'):
        _bind_named_counterparts(turn, items, groups, shared)
        if _check_prior_item_coverage(turn, items, declaration.get('priorScope')) and declaration.get('priorScope'):
            raise AnalysisError('INVALID_COMPARISON', '已选用原值对照，请把原值项加入对应比较组，或省略 groups 自动配对。')
    requested = calculation_quote(question, items, declaration.get('calculationQuote'))
    operation = declaration.get('calculation')
    if operation and (operation != 'REMAINING_FORECAST' or not declaration.get('calculationQuote')):
        raise AnalysisError('INVALID_COMPARISON', '剩余预计测算需要关联用户要求测算的原话和两个来源项。')
    _mark_annual_values(items, question, requested)
    presentation = _period_statistics(question, items, requested)
    return {'items': items, 'shared': shared, 'groups': [[items[i-1]['id'] for i in g] for g in groups],
            **({'declaredScenario': target_scene} if target_scene else {}),
            **({'calculationQuote': requested} if requested else {}),
            **({'calculation': operation} if operation else {}),
            **({'presentation': presentation} if presentation else {}),
            **({'groupBy': [calendar_group]} if calendar_group else {})}


def _mark_annual_values(items, question, calculation):
    """Keep a requested annual amount distinct from its peer's finer calendar series."""
    from .dimension_scopes import scenario_name
    if not any(((i.get('periodRequest') or {}).get('start') or {}).get('type') in ('MONTH', 'QUARTER')
               for i in items):
        return
    text = re.sub(r'\s+', '', question)
    arithmetic = re.sub(r'\s+', '', calculation or '')
    for item in items:
        period = item.get('periodRequest') or {}
        start = period.get('start') or {}
        scene = scenario_name(item.get('scenario'))
        if period.get('kind') != 'PERIOD' or start.get('type') != 'YEAR' or not start.get('year') or not scene:
            continue
        operand = r'(?:全年|年度)(?:的)?' + re.escape(scene) + r'(?:数|值)?'
        explicit_total = re.search(operand + r'(?:完成(?:额)?|发生额|金额|总额|合计|总量)?(?:是多少|为多少|多少|总额|合计)', text)
        used_in_calculation = re.search(operand + r'(?:完成额|发生额|金额|总额|合计)?(?:扣除|减去?|[−－-]|和|与)', arithmetic)
        if explicit_total or (used_in_calculation and re.search(r'减|扣除|算出|计算|测算', arithmetic)):
            item['annualValueYear'] = start['year']


def _calendar_group(label):
    return bool(re.fullmatch(r'(?:按|分|逐)?(?:月份?|月度|季度?|年|半年|周|旬|日)(?:分组|汇总)?', str(label).strip()))


def missing_annual_operands(turn, artifact):
    """Require the selected evidence to contain each annual operand of a mixed-period calculation."""
    from .dimension_scopes import scenario_name
    from .period_trends import observed_period
    plan = turn.state.get('comparisonPlan') or {}
    required = [i for i in plan.get('items', []) if i.get('annualValueYear')]
    if not required:
        return []
    facts = [f for f in artifact.get('facts', []) if f.get('valueState') in ('PRESENT', 'NO_DATA', 'NULL')]
    def annual_fact(item, fact):
        names = fact.get('dimensionNames') or {}
        scene = names.get('MD_SCENE') or (fact.get('dimensions') or {}).get('MD_SCENE')
        members = set(names.values()) | {fact.get('measureName'), fact.get('formName'), fact.get('taskName')}
        selectors = [edit.get('selector') for edit in turn.state.get('scopeEdits', []) if edit.get('selector')]
        return (observed_period(fact) == f"{item['annualValueYear']}N0001"
                and scenario_name(scene) == scenario_name(item.get('scenario'))
                and set(item.get('terms', [])) <= members
                and set(plan.get('shared', [])) <= members
                and all(s.get('type') == 'VALUES' and members.intersection(s.get('members', [])) for s in selectors)
                and all(not item.get(k) or item[k] == fact.get(k + 'Name') for k in ('form', 'task'))
                and all(members.intersection(values) for values in item.get('dimensions', {}).values()))

    pending = [i for i in required if not any(annual_fact(i, f) for f in facts)]
    if not pending:
        return []
    sources = matching_sources(turn, plan)
    missing = []
    for item in pending:
        source = sources.get(item['id'])
        if source:
            # The application can return a year at its native form grain, including
            # confirmed empty rows. Preserve that grain and its selected coordinates.
            refs = {f.get('captureRef') for f in facts} | set(artifact.get('captureRefs', []))
            rows = [(rs.get('context', {}).get('formName'), row) for rs in source.selected_receipt['data']['resultSets']
                    for row in rs.get('rows', [])]
            if source.capture_ref in refs and all(any(
                    source.capture_ref in {f.get('captureRef'), *f.get('captureRefs', [])}
                    and (not form or f.get('formName') == form)
                    and all((f.get('dimensions') or {}).get(k) == v for k, v in row.get('dimensions', {}).items())
                    and f.get('valueState') == row.get('valueState')
                    and observed_period(f) == observed_period(row) for f in facts) for form, row in rows):
                continue
        missing.append({'targetId': item['id'], 'terms': item['terms'], 'year': item['annualValueYear'],
                        'scenario': item['scenario'], 'requiresSourceQuery': source is None})
    return missing


def _source_scene_names(result):
    rows = result.get('rows') or []
    codes = {row.get('dimensions', {}).get('MD_SCENE') for row in rows}
    if len(codes) != 1 or None in codes:
        return set()
    code, = codes
    labels = {row.get('dimensionNames', {}).get('MD_SCENE') for row in rows}
    names = {code}
    if len(labels) == 1 and None not in labels:
        names.update(labels)
    for match in result.get('resolvedTerms', []):
        if (match.get('dimensionCode') or match.get('baseDataCode')) == 'MD_SCENE' and match.get('objectCode') == code:
            names.update(filter(None, (match.get('term'), match.get('label'))))
    return names


def _bind_named_counterparts(turn, items, groups, shared):
    """An explicitly paired form and metric can keep its source members across a period or scenario change."""
    from .adapters.budget_v2 import receipt_from_capture
    from .query_lineage import selected_business_rows
    for index, item in enumerate(items, 1):
        if (not item.get('terms') or not (item.get('periodRequest') or item.get('scenario'))
                or any(item.get(key) for key in ('sourceRef','membersRef','coordinateSourceRef','dimensions'))):
            continue
        paired = [g for g in groups if index in g]
        if len(paired) != 1 or len(paired[0]) != 2:
            continue
        partner = items[next(p for p in paired[0] if p != index)-1]
        if not (ref := partner.get('sourceRef')):
            continue
        try:
            capture, selection, result = _source_result(turn, ref)
        except AnalysisError as error:
            if error.code == 'COMPARISON_SOURCE_RANGE':
                continue
            raise
        form = result['context']['formName']
        # The new scenario has its own selector. A repeated label in terms does
        # not change the form or expense member identified by the paired receipt.
        terms = set(item['terms']) - {item.get('scenario')}
        metric_terms = _metric_terms(result)
        if form not in terms or not terms & metric_terms or not terms <= metric_terms | {form}:
            continue
        rows = [r for _, selected in selected_business_rows(receipt_from_capture(capture),selection) for r in selected]
        if not rows:
            continue
        common = set.intersection(*(set((r.get('dimensionNames') or {}).values()) for r in rows))
        if not set(shared) <= common | terms or item.get('form') not in (None,form):
            continue
        if item.get('task') not in (None,result['context'].get('taskName')):
            continue
        changes = dict(item)
        edits = turn.state.get('scopeEdits') or ()
        if edits:
            if any((edit.get('selector') or {}).get('type') != 'VALUES' for edit in edits):
                continue
            # An explicitly selected coordinate is sent once. MEMBERS already fixes
            # its source population and cannot be combined with another population selector.
            changes['dimensions'] = {edit['dimensionHint']:edit['selector']['members'] for edit in edits}
        item.update(_requery_conditions(turn,ref,changes,shared))


def _repeats_source_point(capture, selection, result, item):
    """An archived, single observed value may be cited with its period and business coordinates."""
    from .adapters.budget_v2 import receipt_from_capture
    from .budget_period_selection import type_code
    from .dimension_scopes import concept
    from .member_filters import source_labels
    from .query_lineage import selected_business_rows

    receipt = receipt_from_capture(capture)
    if receipt.get('status') != 'SUCCEEDED':
        return False
    rows = [r for _, selected in selected_business_rows(receipt, selection) for r in selected]
    if len(rows) != 1 or rows[0].get('valueState') not in ('PRESENT', 'NULL', 'NO_DATA'):
        return False
    row = rows[0]
    dims = row.get('dimensions') or {}
    names = row.get('dimensionNames') or {}
    if item.get('scenario') and item['scenario'] not in _source_scene_names({**result, 'rows': rows}):
        return False
    if period := item.get('periodRequest'):
        point = period.get('start') or {}
        kind = type_code(point.get('type'))
        index = point.get('period', 1 if kind == 'N' else None)
        if (set(period) != {'kind', 'start'} or period['kind'] != 'PERIOD'
                or set(point) - {'type', 'year', 'period'} or type(point.get('year')) is not int
                or type(index) is not int or not kind):
            return False
        if row.get('dataPeriod') != f"{point['year']:04d}{kind}{index:04d}" or dims.get('DATATIME') != row['dataPeriod']:
            return False
    labels = source_labels(rows, [result['context']])
    for dimension in result['context'].get('dimensions', ()):
        if dimension.get('code') and dimension.get('name'):
            labels.setdefault(dimension['code'], set()).add(dimension['name'])
    for hint, members in (item.get('dimensions') or {}).items():
        axes = [k for k in dims if concept(k) == concept(hint) or any(concept(label) == concept(hint) for label in labels.get(k, ()))]
        if len(axes) != 1 or len(members) != 1:
            return False
        key, = axes
        if not dims[key] or members[0] not in (dims[key], names.get(key)):
            return False
    return True


def _check_source_terms(result, repeated, requested_scene):
    names = set(result.get('resolvedTitleTerms') or [])
    names.update((result['context']['formName'], requested_scene))
    for match in result.get('resolvedTerms', []):
        names.update((match.get('term'), match.get('label')))
    if not set(repeated) <= names:
        raise AnalysisError('COMPARISON_SOURCE_TARGET', '提供的指标与所选来源不符，请选择对应来源或单列查询项。')


def _check_prior_item_coverage(turn, items, prior_scope=None):
    # The count refers to previously delivered items, not to the number of new comparison operands.
    question = turn.state.get('request', '')
    cited = re.search(r'(?:刚才|上面|上述|前面|上次)(?:的)?\s*([两二三四五六七八九十]|[1-9][0-9]*)\s*项\s*(?:数据|结果|预算)?\s*(?:分别|各自|逐项|都)', question)
    if not prior_scope and not cited:
        return
    contexts = [ctx for ctx in turn.state.get('businessContexts', ()) if ctx.get('kind') == 'DELIVERED']
    if prior_scope:
        delivered = next((ctx for ctx in reversed(contexts) if ctx.get('contextRef') == prior_scope['contextRef']), {})
    else:
        delivered = contexts[-1] if contexts else {}
    scope = delivered.get('subjectScope') or {}
    if scope.get('basis') != 'DELIVERED_BUSINESS_TABLES':
        if prior_scope:
            raise AnalysisError('INVALID_COMPARISON', '所选上下文没有已交付的业务表范围，请从来源目录选择。')
        return
    from .source_views import SELECTION_FIELDS
    def identity(selection):
        return digest({key: selection[key] for key in SELECTION_FIELDS if key in selection})
    expected = {identity(sel) for sel in scope.get('selections', [])}
    delivered_selections = expected
    if prior_scope and prior_scope.get('sourceRefs'):
        selected = {identity(turn.service.store.get_source_view(turn.service.owner, ref)['selection']) for ref in prior_scope['sourceRefs']}
        if not selected <= expected:
            raise AnalysisError('INVALID_COMPARISON', '选择的部分来源须属于指定的那次交付。')
        expected = selected
    count = len(expected)
    if not prior_scope:
        number = cited[1].replace('两', '二')
        quoted_count = int(number) if number.isdigit() else '二三四五六七八九十'.index(number) + 2
        if count != quoted_count:
            return
    refs = {item[key] for item in items for key in ('sourceRef', 'membersRef', 'coordinateSourceRef') if item.get(key)}
    present = {identity(turn.service.store.get_source_view(turn.service.owner, ref)['selection']) for ref in refs}
    if prior_scope and (present & delivered_selections) - expected:
        raise AnalysisError('INVALID_COMPARISON', '此项来自用户所选子集以外的上次结果，请核对比较范围。')
    # A fresh, explicitly scoped lookup can revisit the same form and measure as well.
    fresh = [i for i in items if i.get('form') and not any(i.get(k) for k in ('sourceRef','membersRef','coordinateSourceRef'))]
    if not prior_scope and fresh and expected - present:
        from .adapters.budget_v2 import receipt_from_capture
        from .query_lineage import selected_result_sets
        for selection in scope['selections']:
            key = identity(selection)
            if key in present:
                continue
            capture = turn.service.store.get_capture(turn.service.owner, selection['captureRef'])
            results = selected_result_sets(receipt_from_capture(capture), selection)
            if len(results) != 1:
                continue
            result, = results
            terms = {m['term'] for m in result.get('resolvedTerms',[]) if m.get('term')
                     and (m.get('dimensionCode') or m.get('baseDataCode')) not in ('MD_SCENE','DATATIME','MD_ORG')}
            terms.update(result.get('resolvedTitleTerms') or [])
            if terms and any(i['form'] == result['context'].get('formName') and terms <= set(i.get('terms',[])) for i in fresh):
                present.add(key)
    if not expected <= present:
        raise AnalysisError('INCOMPLETE_COMPARISON_SCOPE',
                            f'用户要求逐项对照上次交付的 {count} 项。请分别绑定各项来源，并为每项登记新的对照条件。',
                            {'contextRef': delivered.get('contextRef'), 'expected': count, 'covered': len(expected & present)})
    # A changed-coordinate lookup uses the previous selection as MEMBERS.
    # When each previous value is itself a comparand, include its observed
    # FACTS as well. A request that only switches the lookup keeps the new values.
    comparison = question[cited.end():] if cited else ''
    include_previous = prior_scope.get('includePreviousValues', False) if prior_scope else bool(re.match(r'\s*(?:和|与|跟|同)', comparison)
            and re.search(r'对比|比较|对照|比一[比下]|相比|比比', comparison)
            and not re.search(r'(?:只|仅)(?:需|要)?(?:列|给|展示|显示)|(?:不用|无需|不要)重复',question))
    if not include_previous:
        return
    if prior_scope:
        original = {identity(turn.service.store.get_source_view(turn.service.owner, item['sourceRef'])['selection'])
                    for item in items if item.get('sourceRef')}
        if expected <= original:
            return
    if len(items) == count:
        sources = [item.get('membersRef') or item.get('coordinateSourceRef') for item in items]
        if all(sources) and len(set(sources)) == count:
            return sources
    if prior_scope:
        raise AnalysisError('INCOMPLETE_COMPARISON_SCOPE', '原值与新条件无法逐项配对，请在比较项中选择原值来源并指定对照组。')


def _source_result(turn, source_ref):
    from .adapters.budget_v2 import receipt_from_capture
    from .query_lineage import selected_result_sets
    store, owner = turn.service.store, turn.service.owner
    source = store.get_source_view(owner, source_ref)
    selection = source['selection']
    cap = store.get_capture(owner, selection['captureRef'])
    sets = selected_result_sets(receipt_from_capture(cap), selection)
    if len(sets) != 1 or not sets[0].get('context', {}).get('formName') or not source.get('rowCount'):
        raise AnalysisError('COMPARISON_SOURCE_RANGE', '所选原值没有唯一的可取数表样和成员范围。分列新查询项，或从来源目录选择具体结果。')
    return cap, selection, sets[0]


def _source_period_caption(caption, rows):
    """Recognize a display caption only when it describes one observed period and scenario."""
    if not any(ch.isdecimal() for ch in caption):
        return False
    from .budget_period_selection import annual_caption_year
    from .dimension_scopes import scenario_name
    from .period_trends import observed_period, period_code
    coordinates = {(observed_period(row), row.get('dimensions', {}).get('MD_SCENE'),
                    row.get('dimensionNames', {}).get('MD_SCENE')) for row in rows}
    if len(coordinates) != 1:
        return False
    period, code, name = coordinates.pop()
    if not period or not code:
        return False
    label = ''.join(caption.split())
    dates = {label}
    for scene in filter(None, (code, name, scenario_name(name), scenario_name(code))):
        if label.endswith(scene):
            dates.add(label[:-len(scene)])
        if label.startswith(scene):
            dates.add(label[len(scene):])
    return any(period_code(date) == period or
               (period[4:] == 'N0001' and annual_caption_year(date) == int(period[:4])) for date in dates)


def _reuse_observed_period(item, source, question):
    """A display label on a selected result can repeat a proven coordinate in a follow-up."""
    from .budget_period_selection import type_code
    from .period_trends import observed_period
    request = item.get('periodRequest') or {}
    caption = item.get('periodText')
    point = request.get('start') or {}
    if (not caption or _period_quote(caption, question) or set(request) != {'kind','start'}
            or request['kind'] != 'PERIOD' or set(point) - {'year','type','period'}
            or type(point.get('year')) is not int):
        return
    kind = type_code(point.get('type'))
    number = point.get('period', 1 if kind == 'N' else None)
    rows = source.get('rows') or []
    if (kind in ('N','J','Y') and type(number) is int
            and {observed_period(r) for r in rows} == {f"{point['year']:04d}{kind}{number:04d}"}
            and _source_period_caption(caption, rows)):
        item.pop('periodRequest')
        item.pop('periodText')


def _requery_conditions(turn, source_ref, changes, shared=()):
    from .adapters.budget_v2 import receipt_from_capture
    cap, selection, rs = _source_result(turn, source_ref)
    changed_dims = ({'MD_SCENE'} if changes.get('scenario') else set()) | ({'DATATIME'} if changes.get('periodRequest') else set())
    rows = rs.get('rows') or []
    overrides = changes.get('dimensions') or {}
    if overrides:
        from .member_filters import source_labels
        from .dimension_scopes import concept
        scope_dims = rs['context'].get('dimensions', [])
        labels = source_labels(rows, [])
        for dim in scope_dims:
            if dim.get('code') and dim.get('name'):
                labels.setdefault(dim['code'], set()).add(dim['name'])
        keys = {k for row in rows for k in row.get('dimensions', {})}
        for hint in overrides:
            matching = [k for k in keys if concept(k)==concept(hint) or
                        any(concept(name)==concept(hint) for name in labels.get(k, ()))]
            if len(matching) != 1:
                raise AnalysisError('COMPARISON_SOURCE_RANGE', f'原来源未唯一标明维度“{hint}”，请按新范围独立取数。')
            changed_dims.add(matching[0])
    term_dimensions = changed_dims | ({'MD_SCENE'} if overrides else set())
    terms = [m['term'] for m in rs.get('resolvedTerms', []) if m.get('term')
             and (m.get('dimensionCode') or m.get('baseDataCode')) not in term_dimensions]
    terms.extend(rs.get('resolvedTitleTerms') or [])
    if not terms:
        raise AnalysisError('COMPARISON_SOURCE_TARGET', '原结果未记录可复用的指标条件。用 terms 指明本项要查的业务指标。')
    result = {'membersRef': source_ref, 'form': rs['context']['formName'], 'terms': list(dict.fromkeys(terms))}
    if overrides:
        # MEMBERS fixes the old population. Build a fresh lookup from the selected receipt.
        result.pop('membersRef')
        result['coordinateSourceRef'] = source_ref
        result['dimensions'] = dict(overrides)
        if task := rs['context'].get('taskName'):
            result['task'] = task
        defaults = {d['code']:d.get('value') for d in rs['context'].get('dimensions', [])
                    if d.get('code') and d.get('origin') == 'FORM_DEFAULT'}
        retained = {k for row in rows for k in row.get('dimensions', {})} - changed_dims - {'DATATIME'}
        for key in sorted(retained):
            codes = {row.get('dimensions', {}).get(key) for row in rows}
            if None in codes or len(codes) != 1:
                raise AnalysisError('COMPARISON_SOURCE_RANGE', f'原来源的 {key} 含多个条件，请为比较项明确范围。')
            code = codes.pop()
            name = rows[0].get('dimensionNames', {}).get(key) or code
            if key == 'MD_SCENE':
                result['scenario'] = name
            elif defaults.get(key) == code:
                # A form default can be a technical total without a searchable member. Verify it after reading.
                result.setdefault('expectedDefaults', {})[key] = code
            elif not any((m.get('dimensionCode') or m.get('baseDataCode')) == key for m in rs.get('resolvedTerms', [])):
                result['dimensions'][key] = [name]
        if not changes.get('periodRequest'):
            from .query_lineage import original_request
            original = original_request(cap, receipt_from_capture(cap), selection, rs.get('resultSetId'))
            previous = (original.get('scope') or {}).get('periodRequest')
            if previous and not any((previous.get(p) or {}).get(k) is not None for p in ('start','end') for k in ('offset','yearOffset')):
                result['periodRequest'] = previous
            else:
                periods = sorted({r.get('dataPeriod') for r in rows if r.get('dataPeriod')})
                from .budget_period_selection import bounds
                if (not periods or any(not bounds(p) or p[4] != periods[0][4] for p in periods)
                        or any(bounds(x)[1] != bounds(y)[0] for x, y in zip(periods, periods[1:]))):
                    raise AnalysisError('COMPARISON_PERIOD_REFERENCE', '原结果未形成唯一连续时期，请明确比较项的时期。')
                def point(code):
                    return {'type': {'N':'YEAR','J':'QUARTER','Y':'MONTH'}[code[4]], 'year':int(code[:4]),
                            **({'period':int(code[5:])} if code[4] != 'N' else {})}
                result['periodRequest'] = {'kind':'PERIOD','start':point(periods[0])} if len(periods) == 1 else {
                    'kind':'RANGE','start':point(periods[0]),'end':point(periods[-1])}
    # A MEMBERS read already binds these exact coordinates. Re-emitting the organization
    # as a free-text filter would ask inheritance to restore the population it just replaced.
    if shared:
        rows = rs.get('rows') or []
        fixed = {k: v for k, v in (rows[0].get('dimensionNames') or {}).items() if v in shared} if rows else {}
        for row in rows[1:]:
            if not fixed:
                break
            names = row.get('dimensionNames') or {}
            fixed = {k: v for k, v in fixed.items() if names.get(k) == v}
        same_calendar_and_scene = not changed_dims.intersection({'DATATIME','MD_SCENE'})
        result['boundShared'] = [t for t in shared if t in result['terms'] or t in fixed.values() or t == result['form']
                                 or (same_calendar_and_scene and _source_period_caption(t, rows))]
    period = changes.get('periodRequest')
    if period and not (period.get('referenceDate') or period.get('referencePeriod')) and any(
            k in (period.get(point) or {}) for point in ('start', 'end') for k in ('offset', 'yearOffset')):
        periods = {row['dataPeriod'] for row in rs.get('rows', []) if row.get('dataPeriod')}
        if len(periods) != 1:
            raise AnalysisError('COMPARISON_PERIOD_REFERENCE', '原结果含多个数据时期。请明确本项参照时期，或分项查询各期。')
        result['periodRequest'] = {**period, 'referencePeriod': periods.pop()}
    return result


def requests(plan):
    # Distinct selectors on the same dimension have independent inheritance.
    from .dimension_scopes import concept
    choices = {}
    for item in plan['items']:
        for axis, members in item.get('dimensions', {}).items():
            choices.setdefault(concept(axis), set()).add(tuple(sorted(members)))
    separate = {axis for axis, selectors in choices.items() if len(selectors) > 1}
    batches = {}
    common_fields = ('periodRequest', 'periodText', 'scenario', 'form', 'task', 'membersRef', 'coordinateSourceRef', 'annualValueYear')
    for item in plan['items']:
        coordinates = sorted({(concept(axis), tuple(sorted(members))) for axis, members in item.get('dimensions', {}).items()
                              if concept(axis) in separate})
        key = (('FACTS', item['id']) if item.get('sourceRef') else
               ('INTENT', digest([[item.get(k) for k in common_fields], coordinates])))
        batches.setdefault(key, []).append(item)
    for items in batches.values():
        ids = [item['id'] for item in items]
        if items[0].get('sourceRef'):
            yield ids, {'contractVersion': '2.0', 'basis': {'kind': 'FACTS', 'sourceRef': items[0]['sourceRef']}}
            continue
        targets = [{'id': item['id'], 'businessPhrases': [{'text': t} for t in item['terms']],
                    **({'periodText': item['periodText']} if item.get('periodText') else {})} for item in items]
        relations = []
        for group in plan['groups']:
            included = [i for i in group if i in ids]
            if len(included) > 1:
                relations.append({'type': 'COMPARE', 'targetIds': included})
        scope = {'periodRequest': items[0]['periodRequest']} if items[0].get('periodRequest') else {}
        for name in ('task', 'form'):
            if items[0].get(name):
                scope[name + 'Names'] = [items[0][name]]
        selectors = {}
        for item in items:
            for index, (dimension, members) in enumerate(item.get('dimensions', {}).items()):
                identity = (concept(dimension), tuple(sorted(members)))
                selector = selectors.setdefault(identity, {
                    'id': item['id'] + 'd' + str(index), 'targetIds': [], 'dimensionHint': dimension,
                    'selector': {'type': 'VALUES', 'members': members}})
                if item['id'] not in selector['targetIds']:
                    selector['targetIds'].append(item['id'])
        dimensions = list(selectors.values())
        common_members = set.intersection(*[
            {member for members in item.get('dimensions', {}).values() for member in members}
            for item in items])
        typed_period = items[0].get('periodText') if scope.get('periodRequest') else None
        basis = {'kind': 'MEMBERS', 'sourceRef': items[0]['membersRef']} if items[0].get('membersRef') else {'kind': 'INTENT'}
        grouping = plan.get('groupBy', [])
        if items[0].get('annualValueYear'):
            grouping = [label for label in grouping if not _calendar_group(label)]
        yield ids, {'contractVersion': '2.0', 'basis': basis, 'selection': 'CELLS', 'scope': scope,
                    **({'groupBy': grouping} if plan.get('groupBy') else {}),
                    'intentDraft': {'sharedConditions': [{'text': t} for t in dict.fromkeys([
                                        *(t for t in plan['shared'] if t != typed_period and t not in common_members
                                          and t not in items[0].get('boundShared', ())
                                          and not all(t in item['terms'] for item in items)),
                                        *([items[0]['scenario']] if items[0].get('scenario') else [])])],
                                    'targets': targets, 'relations': relations,
                                    **({'presentation': plan['presentation']} if plan.get('presentation') else {}),
                                    **({'dimensionScopes': dimensions} if dimensions else {})}}


def bind_shared_member_choices(state, request):
    """Resolve a current shared operand against competing, previously confirmed dimension members."""
    from .dimension_scopes import _scope_aliases, concept, scope_identity

    draft = request.get('intentDraft') or {}
    question = state.get('request') or ''
    shared = {p['text'] for p in draft.get('sharedConditions', ()) if p.get('text') and p['text'] in question}
    history = state.get('inheritedDimensionScopes') or []
    if ((request.get('basis') or {}).get('kind', 'INTENT') != 'INTENT'
            or not shared or not any(r.get('ambiguousScope') for r in history)):
        return
    target_terms = {p.get('text') for target in draft.get('targets', ()) for p in target.get('businessPhrases', ())}
    explicit = {concept(s.get('dimensionHint')) for s in draft.get('dimensionScopes', ())}
    roles, confirmed = {}, {}
    for record in history:
        old = record['draft']
        selector = old['selector']
        members = selector.get('members') or []
        if selector.get('type') != 'VALUES' or len(members) != 1:
            continue
        member = members[0]
        role = scope_identity(record)
        roles.setdefault(member, set()).add(role)
        bindings = record.get('bindings') or []
        if (member not in shared or not record.get('ambiguousScope') or len(role) != 1
                or role[0][0] in ('legacy', 'MD_SCENE', 'DATATIME') or not role[0][1]
                or not (record.get('confirmedSource') or {}).get('scopeId')
                or explicit.intersection(_scope_aliases(record))
                or set(selector) != {'type', 'members'} or len(bindings) != 1):
            continue
        actual = bindings[0].get('condition') or {}
        values = actual.get('values') or []
        if set(actual) == {'dimCode', 'values'} and actual['dimCode'] == role[0][0] and len(values) == 1:
            confirmed.setdefault(role, set()).add((member, values[0]))
    for role, choices in confirmed.items():
        code = role[0][0]
        if len(choices) != 1:
            continue
        member, _ = next(iter(choices))
        named = {term for term in shared if role in roles.get(term, ())}
        if named != {member} or roles[member] != {role} or any(role in roles.get(term, ()) for term in target_terms):
            continue
        draft.setdefault('dimensionScopes', []).append({
            'id': 'shared-' + digest([code, member])[:16], 'dimensionHint': code, 'sourceText': member,
            'selector': {'type': 'VALUES', 'members': [member]}})


def remove_repeated_member_conditions(request):
    """A single named member bound to every target needs only its typed dimension selector."""
    draft = request.get('intentDraft') or {}
    targets = {t['id'] for t in draft.get('targets', ())}
    if not targets or not draft.get('sharedConditions'):
        return
    coverage = {}
    for scope in draft.get('dimensionScopes', ()):
        selector = scope.get('selector') or {}
        members = selector.get('members') or []
        if selector.get('type') == 'VALUES' and len(members) == 1:
            key = scope.get('dimensionHint'), members[0]
            coverage.setdefault(key, set()).update(scope.get('targetIds') or targets)
    bound = {name for (_,name), covered in coverage.items() if targets <= covered}
    draft['sharedConditions'] = [p for p in draft['sharedConditions'] if p.get('text') not in bound]


def confirmed_coordinate_terms(turn, origin, request):
    """Bind unchanged coordinates to the selected receipt when an organization or other member changes."""
    from .query_lineage import scope_terms
    draft = request.get('intentDraft') or {}
    ids = {t['id'] for t in draft.get('targets', [])}
    items = [item for item in turn.state.get('comparisonPlan', {}).get('items', []) if item['id'] in ids]
    sources = {item.get('coordinateSourceRef') for item in items}
    if len(sources) != 1 or None in sources:
        # The previous report can supply a table name for a freshly declared member.
        # This evidence is limited to the table, independent of all value coordinates.
        forms = request.get('scope', {}).get('formNames', [])
        if len(forms) == 1 and items and all(i.get('formSelection') and i.get('form') == forms[0] for i in items):
            from .source_views import register
            selections = {digest(i['formSelection']): i['formSelection'] for i in items}
            for selection in selections.values():
                ref = register(turn, selection)['sourceRef']
                if forms[0] not in scope_terms(turn, origin, {'scope': {'formNames': forms}}, ref):
                    return []
            return forms.copy()
        return []
    ref = sources.pop()
    terms = scope_terms(turn, origin, request, ref)
    _, _, result = _source_result(turn, ref)
    rows = result['rows']
    for scope in draft.get('dimensionScopes', []):
        dimension = scope.get('dimensionHint')
        values = {row.get('dimensionNames', {}).get(dimension) or row.get('dimensions', {}).get(dimension)
                  for row in rows}
        members = scope.get('selector', {}).get('members', [])
        if len(members) == 1 and values == {members[0]}:
            terms.append(members[0])
    return terms


def apply_item_intent(state, request):
    """Prepare one comparison read from its declaration and confirmed coordinates."""
    from .scope_changes import intent_context, merge_intent
    targets = (request.get('intentDraft') or {}).get('targets', [])
    ids = {t['id'] for t in targets}
    plan_items = (state.get('comparisonPlan') or {}).get('items', [])
    items = [i for i in plan_items if i['id'] in ids]
    if not items:
        return
    # In a multi-measure lookup the question can qualify the measures with a
    # common scenario, e.g. “两项的实际支出”. Keep a named measure itself intact.
    intent = state.get('queryIntent') or {}
    from .dimension_scopes import scenario_name
    scene = scenario_name(intent.get('scenario'))
    terms = {term for item in items for term in item.get('terms', [])}
    if len(terms) > 1 and scene in _STANDARD_SCENES and all(
            not item.get('scenario') or scenario_name(item['scenario']) == scene for item in items):
        for phrase in request['intentDraft'].get('sharedConditions', []):
            label = phrase['text']
            if (label not in terms and label != intent.get('metric') and label in state.get('request', '')
                    and label in (scene + '支出', scene + '发生额', scene + '金额')):
                phrase.update(text=scene, sourceText=label)
    if all(i.get('annualValueYear') for i in items) and _calendar_group((state.get('queryIntent') or {}).get('grouping')):
        request.setdefault('groupBy', [])
    # A period may be declared once for independent measures. Use it only
    # when the original question quotes that absolute date and no operand
    # selects another period or adopts historical coordinates.
    period = (state.get('queryIntent') or {}).get('period')
    if (period and not any((request.get('scope') or {}).get(k) for k in ('periodCode','periodRequest'))
            and all(not any(i.get(k) for k in ('periodText','periodRequest','sourceRef','membersRef','coordinateSourceRef'))
                    for i in plan_items)):
        from .budget_period_selection import literal_period
        question = state.get('request') or ''
        quote = _period_quote(period,question)
        point = literal_period(quote,question)
        if point and not re.search(r'\d+\s*[年月]|[一二三四1-4]\s*季度|同期|去年|上月|上季',question.replace(quote,'')):
            request.setdefault('scope', {})['periodRequest'] = point
            for target in targets:
                target['periodText'] = quote
    patch = {}
    # A lookup derived from an observed member keeps that member when only
    # another coordinate changes. The intent summary can also name its form.
    metric = (state.get('previousQueryIntent') or {}).get('metric')
    if metric and all(item.get('coordinateSourceRef') and item.get('terms') == [metric] for item in items):
        patch['metric'] = metric
    for field, key in (('period', 'periodText'), ('scenario', 'scenario'), ('task', 'task'), ('form', 'form')):
        values = {i.get(key) for i in items}
        if len(values) == 1 and None not in values:
            patch[field] = values.pop()
    if patch:
        context = intent_context(state, state.get('followupContext') or {'mode':'CONTINUE'}, patch)
        state['queryIntent'] = merge_intent(state, context, patch)
        state['followupContext'] = context


def batch_coverage(state, request):
    """Attribute literal conditions to the other lookup items without adding them to this lookup."""
    plan = state.get('comparisonPlan') or {}
    active = [t['id'] for t in (request.get('intentDraft') or {}).get('targets', [])]
    lookups = [i for i in plan.get('items', []) if not i.get('sourceRef')]
    if not active or not set(active) < {i['id'] for i in lookups}:
        return None
    question = state['request']

    def scene_quote(item):
        label = item.get('scenario') or ''
        if label and label in question:
            return label
        # These standard captions also have unambiguous short forms in the native scenario dictionary.
        short = label.removesuffix('数')
        if label in ('预算数', '预计数', '实际数') and re.search(re.escape(short) + r'(?!值)', question):
            return short
        return None

    def literals(item):
        members = (v for values in item.get('dimensions', {}).values() for v in values)
        return {s for s in [*item.get('terms', []), scene_quote(item), item.get('task'), item.get('form'), *members]
                if s and s in question}

    used = set(plan.get('shared', []))
    own_periods = set()
    for item in lookups:
        if item['id'] in active:
            used.update(literals(item))
            own_periods.add(item.get('periodText'))
    peers = []
    for item in lookups:
        if item['id'] in active:
            continue
        terms = literals(item) - used
        period = item.get('periodText')
        scenario = scene_quote(item)
        peer = {'targetId': item['id'], 'terms': sorted(terms - {scenario})}
        if scenario in terms:
            peer['scenario'] = scenario
        quote = _period_quote(period, question)
        if quote and period not in own_periods:
            peer['periodText'] = quote
        if terms or 'periodText' in peer:
            peers.append(peer)
    return {'targetIds': active, 'peers': peers} if peers else None


async def execute(turn, plan, reader):
    from .query_recovery import expand_targets
    from .execution_progress import phase
    if not reader:
        return '当前没有可自动执行的预算连接。使用当前会话的取数工具，按登记的项取值。'
    messages = []
    runs = plan.setdefault('runs', [])
    for ids, request in requests(plan):
        if len(ids) == 1 and (objective := plan.get('objectiveBindings', {}).get(ids[0])):
            request['objectiveRef'] = objective
        previous = next((r for r in reversed(runs) if r['items'] == ids), None)
        if previous and previous.get('complete'):
            continue
        if previous and previous.get('needsCorrection'):
            messages.append(previous['error'] + '。请修改指出的字段或采用已返回的候选。')
            continue
        run = {'items': ids, 'refs': []}
        runs.append(run)
        operation = await phase(turn, 'QUERYING', 'RUNNING', toolName='execute_budget_query')
        try:
            refs, error = await reader(turn, request)
            run['refs'] = refs
            if not error and refs:
                run['complete'] = set(ids).issubset(matching_sources(turn, plan))
            if not run.get('complete'):
                error = error or {}
                details = error.get('details') or []
                if isinstance(details, dict):
                    if details.get('releasedConditions'):
                        reasons = [f"检索词“{details.get('retrievalText', '')}”含已解除的条件“{'、'.join(details['releasedConditions'])}”"]
                    elif details.get('reason'):
                        reasons = [f"{details.get('path', '$')}：{details['reason'].splitlines()[0][:220]}"]
                    else:
                        reasons = []
                else:
                    reasons = [str(d['message']) for d in details if isinstance(d, dict) and d.get('message')]
                run['error'] = ' '.join(dict.fromkeys(reasons)) or error.get('message') or '查询未完成，请按回执处理尚未定位的项。'
                if error.get('code') == 'QUERY_SCOPE_SELECTION_REQUIRED':
                    run['error'] += (' 用原词检索任务和表样。若命中原名的业务类型与本轮声明不同，'
                                     '用 AnalysisTask 更新 intent.form 或 intent.task，清除误填字段（null），保留原比较项。')
                run['needsCorrection'] = error.get('retryable') is False or error.get('recoveryAction') == 'CORRECT_REQUEST'
                if error.get('code') == 'QUERY_DRAFT_INCOMPLETE':
                    run['draftRejected'] = True
                    run['unassignedPhrases'] = [phrase for reason in reasons
                        for names in re.findall(r'未归属目标的业务短语[：:]\s*([^。\n]+)', reason)
                        for phrase in re.split('[、，,]', names)]
                labels = ['、'.join(i.get('terms', [])) or i.get('mention', '') for i in plan['items'] if i['id'] in ids]
                messages.append('、'.join(labels) + '：' + run['error'])
                if refs and turn.service.budget_preparation.runner:
                    candidates = await expand_targets(turn, refs, turn.service.budget_preparation.runner)
                    if candidates:
                        messages.append(candidates)
        except AnalysisError as error:
            run['error'] = str(error)
            messages.append('、'.join(ids) + '：' + str(error))
        finally:
            await phase(turn, 'QUERYING', 'COMPLETE' if run.get('complete') else 'FAILED', operation_id=operation)
    if messages and len(runs) == 1 and 'supersededRuns' not in plan:
        for ref in runs[0]['refs']:
            capture = turn.service.store.get_capture(turn.service.owner, ref)
            if capture.get('originalToolName') != 'execute_budget_query':
                continue
            try:
                receipt = turn.service.sources.for_capture(capture).raw_receipt(capture['response'])
            except AnalysisError:
                continue
            extra = _unbound_shared_titles(plan, capture['request'], receipt)
            if extra:
                plan.update(shared=[t for t in plan['shared'] if t not in extra], supersededRuns=runs, runs=[])
                return await execute(turn, plan, reader)
    if messages and _restore_shared_scene(plan, turn.state['request']):
        return await execute(turn, plan, reader)
    if messages and (corrected := _dictionary_comparison(plan, turn.state['request'])):
        plan.update(corrected, supersededRuns=runs, runs=[])
        return await execute(turn, plan, reader)
    if messages and turn.state.get('mode') == 'DIRECT' and len(runs) == 1 and runs[0].get('draftRejected'):
        # Probe the literal name in one native lookup. Delivery still requires a confirmed
        # member on every returned form; an unsuccessful probe cannot cancel a comparison.
        items = plan['items']
        pieces = _split_terms(items)
        if pieces and len(list(requests(plan))) == 1:
            question = turn.state['request']
            unassigned = runs[0].get('unassignedPhrases') or []
            literal = _dictionary_member(question, pieces, unassigned)
            if not unassigned and all(question.count(piece) == 1 for piece in pieces):
                # Older services can reject a draft without naming the missing member.
                # The quoted span is a search candidate until the native result confirms it.
                literal = question[min(question.index(p) for p in pieces):max(question.index(p) + len(p) for p in pieces)]
            if literal and not plan.get('calculationQuote') and not re.search(r'对比|比较|分别|各自|哪个更', question.replace(literal, '')):
                _, probe = next(requests(plan))
                original = probe['intentDraft']['targets'][0]
                probe['intentDraft'].update(targets=[{**original, 'id': 'member', 'businessPhrases': [{'text': literal}]}],
                                            relations=[])
                scopes = probe['intentDraft'].get('dimensionScopes', [])
                if scopes:
                    # _split_terms verifies all items carry the same dimensions. Keep one set for the new target.
                    probe['intentDraft']['dimensionScopes'] = [
                        {**scope, 'targetIds':['member']} for scope in scopes if original['id'] in scope.get('targetIds', [])]
                runs[0]['draftRejected'] = False
                await reader(turn, probe)
                if corrected_member_target(turn, plan):
                    return '已按完整科目取得回执，查询结果按来源表样列示。'
    if messages:
        return '\n\n'.join(messages)
    if turn.state.get('mode') in ('ANALYSIS', 'REPORT') or plan.get('calculationQuote'):
        matched = matching_sources(turn, plan)
        lines = ['已取得以下分析材料。最终交付仍按本轮分析目标执行。', '', '| 取值项 | 取数结果 | 回执 |', '|---|---|---|']
        for operand in comparison_reads(plan, matched):
            lines.append(f"| {operand['label'].replace('|', '｜')} | {operand['status']} | {operand.get('captureRef', '待核实')} |")
        if plan.get('calculationQuote') and turn.state.get('mode') == 'DIRECT':
            instruction = ('用 Calculate 核对所需数值' if turn.state.get('executionPolicy', {}).get('computations', True)
                           else '请使用已核对的计算结果，缺少可引用的结果时说明限制')
            lines.append('\n用户要求“' + plan['calculationQuote'] + '”。' + instruction + '。答复时列出参与比较的数值和运算方向。应用已返回空值时说明可比较的范围。')
        return '\n'.join(lines)
    return '已取得比较所需的回执，宿主正在核对并交付结果表。'


def _unbound_shared_titles(plan, request, receipt):
    """Retry a fresh comparison without an unsupported model-added title restriction."""
    from .budget_dimensions import SYSTEM_DIMENSIONS
    if (receipt.get('status') != 'FAILED' or (receipt.get('error') or {}).get('code') != 'BUDGET_TARGET_UNRESOLVED'
            or request.get('contextText') or (request.get('conditionContext') or {}).get('conditions')
            or (request.get('basis') or {}).get('kind', 'INTENT') != 'INTENT'
            or any(i.get(k) for i in plan['items'] for k in ('sourceRef','membersRef','coordinateSourceRef'))):
        return set()
    targets = (receipt.get('data') or {}).get('targets') or []
    if {t.get('logicalTargetId') or t.get('id') for t in targets} != {i['id'] for i in plan['items']}:
        return set()
    question = ''.join(request.get('question', '').split())
    unbound = {t for t in plan.get('shared', ()) if ''.join(t.split()) not in question}
    for target in targets:
        # Keep the original subject and every typed coordinate. A failed title
        # alone is insufficient proof when no literal business member was bound.
        if not any(term.get('term') and ''.join(term['term'].split()) in question and
                   any(c.get('baseDataCode') and c['baseDataCode'] not in SYSTEM_DIMENSIONS
                       for c in term.get('anyOf', ())) for term in target.get('allOf', ())):
            return set()
        unbound.intersection_update(target.get('titleTerms') or ())
    return unbound


def _restore_shared_scene(plan, question):
    """Retry the same operands when the dictionary identifies the omitted common scenario."""
    from .dimension_scopes import concept, scenario_name
    declared = scenario_name(plan.get('declaredScenario'))
    runs = plan.get('runs', [])
    if not declared or not runs or any(not r.get('draftRejected') for r in runs):
        return False
    if any(i.get('scenario') or i.get('sourceRef') or i.get('membersRef') or i.get('coordinateSourceRef')
           or any(concept(d) == '情景' for d in i.get('dimensions', ())) for i in plan['items']):
        return False
    if any(other in question for other in _STANDARD_SCENES - {declared}):
        return False
    missing = {tuple(dict.fromkeys(r.get('unassignedPhrases', ()))) for r in runs}
    if len(missing) != 1:
        return False
    phrases, = missing
    if len(phrases) != 1:
        return False
    phrase, = phrases
    if phrase not in question or scenario_name(phrase) != declared or phrase in plan['shared']:
        return False
    plan['shared'].append(phrase)
    for run in runs:
        run['needsCorrection'] = False
    return True


def _split_terms(items, form_names=()):
    if len(items) < 2 or any(set(item) - {'id', 'terms', 'periodText', 'periodRequest', 'scenario', 'form', 'task','dimensions'}
                              or not item.get('terms') for item in items):
        return None
    groups = [set(item['terms']) for item in items]
    common = set.intersection(*groups)
    pieces = [group - common for group in groups]
    if any(len(piece) != 1 for piece in pieces):
        return None
    terms = [next(iter(piece)) for piece in pieces]
    if any(not all(piece in label for piece in terms) for label in common.difference(form_names)):
        return None
    if len(set(terms)) != len(terms) or any(any(i.get(k) != items[0].get(k) for k in
            ('periodText', 'periodRequest', 'scenario', 'form', 'task','dimensions')) for i in items[1:]):
        return None
    return terms


def _dictionary_member(question, pieces, phrases):
    names = {phrase.strip() for phrase in phrases if phrase.strip()}
    names = {name for name in names if name in question and all(
        piece != name and piece in name and piece not in question.replace(name, '') for piece in pieces)}
    return names.pop() if len(names) == 1 else None


def _dictionary_comparison(plan, question):
    """Restore a dictionary-reported compound while preserving each separately requested coordinate."""
    runs = plan.get('runs', [])
    if len(runs) < 2 or 'supersededRuns' in plan or not all(r.get('unassignedPhrases') for r in runs):
        return None
    by_id = {item['id']: item for item in plan['items']}
    if {i for run in runs for i in run['items']} != set(by_id):
        return None
    items, aliases = [], {}
    for run in runs:
        same_scope = [by_id[i] for i in run['items']]
        pieces = _split_terms(same_scope)
        if not pieces or any(len(item['terms']) != 1 for item in same_scope):
            return None
        name = _dictionary_member(question, pieces, run['unassignedPhrases'])
        if not name:
            return None
        if items and items[0]['terms'] != [name]:
            return None
        item = {**same_scope[0], 'terms': [name]}
        item['id'] = 'cmp' + str(len(items) + 1) + '_' + digest([name, run['items']])[:10]
        items.append(item)
        aliases.update(dict.fromkeys(run['items'], item['id']))
    groups = []
    for group in plan['groups']:
        mapped = list(dict.fromkeys(aliases[i] for i in group))
        if len(mapped) < 2:
            return None
        if mapped not in groups:
            groups.append(mapped)
    return {'items': items, 'groups': groups}


def _same_split_attempt(attempt, successful, pieces, form_names):
    """A rejected draft can be superseded when only the spelling and placement of its terms changed."""
    for key in ('scope', 'conditionContext', 'groupBy', 'purpose'):
        if attempt.get(key) != successful.get(key):
            return False
    # The query contract supplies these same defaults to an omitted selection or basis.
    for key, default in (('basis', {'kind': 'INTENT'}), ('selection', 'CELLS')):
        if attempt.get(key, default) != successful.get(key, default):
            return False
    before, after = (request.get('intentDraft') or {} for request in (attempt, successful))
    if (set(before) - {'targets','sharedConditions','relations','dimensionScopes'}
            or any(link.get('type') != 'COMPARE' for link in before.get('relations', ()))):
        return False
    selectors = _comparison_dimensions(after)
    old_selectors = _comparison_dimensions(before)
    if not selectors or len(selectors) != 1 or not old_selectors:
        return False
    selected, = selectors.values()
    if any(dimensions != selected for dimensions in old_selectors.values()):
        return False
    def texts(fields):
        return {field['text'] for field in fields if field.get('text')}
    shared = texts(after.get('sharedConditions', ()))
    if not texts(before.get('sharedConditions', ())) <= shared:
        return False
    dated = ''.join((after['targets'][0].get('periodText') or '').split())
    period_quotes = {dated, *(dated + ''.join(word.split()) for word in shared)}
    fragments = []
    for target in before.get('targets', ()):
        if (set(target) - {'id','periodText','businessPhrases'}
                or ''.join((target.get('periodText') or '').split()) not in period_quotes):
            return False
        terms = texts(target.get('businessPhrases', ())).difference(form_names)
        if len(terms) != 1:
            return False
        fragments.extend(terms)
    whole = texts(after['targets'][0].get('businessPhrases', ())).difference(form_names)
    return sorted(fragments) == sorted(pieces) or (len(fragments) == 1 and set(fragments) == whole)


def corrected_member_target(turn, plan):
    """A dictionary-confirmed single member can supersede a rejected split of its name."""
    from .adapters.budget_v2 import budget_receipt, receipt_from_capture
    from .budget_period_selection import checked_period_groups, verified_partial_periods
    if len(plan.get('items', ())) < 2:
        return None
    runs = plan.get('runs', [])
    registered = {ref for run in runs for ref in run.get('refs', [])}
    if not registered or any(run.get('complete') for run in runs):
        return None
    refs = turn.state.get('queryCaptureRefs', [])
    if not set(registered) <= set(refs):
        return None
    captures = [turn.service.store.get_capture(turn.service.owner, ref) for ref in reversed(refs)]
    identities, corrected = set(), []
    accepted = None
    for cap in captures:
        if cap.get('originalToolName') != 'execute_budget_query':
            continue
        request = cap.get('request') or {}
        if cap.get('turnKey') != turn.state.get('turnKey') or request.get('question') != turn.state['request']:
            return None
        try:
            raw = budget_receipt(cap['response'])
            context = raw.get('context') or {}
            # A corrected request can open a fresh query session on the same immutable source.
            if all(context.get(k) for k in ('sourceId','snapshotId','schemaHash')):
                key = (cap.get('connectionFingerprint'), context['sourceId'], context['snapshotId'], context['schemaHash'])
            else:
                key = (cap.get('connectionFingerprint'), raw.get('querySessionId'), context.get('contextId'))
            if not all(key):
                return None
            identities.add(key)
            if raw.get('status') == 'FAILED':
                code = (raw.get('error') or {}).get('code')
                failed_data = raw.get('data') or {}
                if (code in ('QUERY_DRAFT_EVIDENCE_INVALID', 'QUERY_DRAFT_PERIOD_UNRESOLVED')
                        and not failed_data.get('resultSets') and accepted and _same_split_attempt(request, *accepted)):
                    continue
                issues = failed_data.get('unresolvedGroups') or []
                unresolved = (code == 'BUDGET_TARGET_UNRESOLVED' and issues and not failed_data.get('resultSets')
                              and all(i.get('code') == 'TARGET_DISCOVERY_UNRESOLVED' for i in issues))
                if code != 'QUERY_DRAFT_INCOMPLETE' and not unresolved:
                    return None
                if (not accepted or failed_data.get('resultSets')
                        or request != accepted[0] and not _same_split_attempt(request, *accepted)):
                    return None
                continue
            if cap.get('captureRef') in registered or raw.get('status') not in ('SUCCEEDED', 'PARTIAL'):
                return None
            receipt = receipt_from_capture(cap)
            data = receipt['data']
            sets = data.get('resultSets', [])
            period_groups = checked_period_groups(sets[0]) if len(sets) == 1 else []
            if period_groups:
                first = period_groups[0][0]
                def series(group):
                    return group['measureCode'], {k:v for k,v in group['dimensions'].items() if k != 'DATATIME'}
                if any(group['method'] not in ('NATIVE', 'SUM') or series(group) != series(first)
                       for group, _ in period_groups):
                    return None
            if raw['status'] == 'PARTIAL':
                if not period_groups or not verified_partial_periods(receipt):
                    return None
            elif not data.get('complete') or data.get('unresolvedGroups'):
                return None
        except AnalysisError:
            return None
        draft = request.get('intentDraft') or {}
        targets = draft.get('targets', [])
        if (len(targets) != 1 or draft.get('relations')
                or not sets or not period_groups and any(len(rs.get('rows', [])) != 1 for rs in sets)
                or (request.get('basis') or {}).get('kind', 'INTENT') != 'INTENT'):
            return None
        members = [{(m['baseDataCode'], m['objectCode'], m['label']) for m in rs.get('resolvedTerms', [])
                    if m.get('label') and m['label'] == m.get('term') and m.get('objectCode') and m.get('baseDataCode')}
                   for rs in sets]
        forms = {(rs.get('context') or {}).get('formName') for rs in sets}
        form_names = forms if len(forms) == 1 and None not in forms else set()
        terms = _split_terms(plan['items'], form_names)
        if not terms:
            return None
        question = request['question']
        candidates = [{member for member in found if member[2] in question
                       and all(term != member[2] and term in member[2] for term in terms)} for found in members]
        if any(len(found) != 1 for found in candidates):
            return None
        members = [next(iter(found)) for found in candidates]
        names = {member[2] for member in members}
        if len(names) != 1:
            return None
        if len(set(members)) > 1:
            # One requested label can have independent readings in different forms.
            # Keep every source, including a confirmed empty cell, visible in the normal point-query table.
            form_keys = {(result.get('context', {}).get('target') or {}).get('formBindingKey') for result in sets}
            if (not all(forms) or len(forms) != len(sets) or not all(form_keys) or len(form_keys) != len(sets)
                    or any(row.get('dimensions', {}).get(axis) != code or not row.get('originRefs')
                           for result, (axis, code, _) in zip(sets, members) for row in result['rows'])):
                return None
        name = names.pop()
        outside = question.replace(name, '')
        if (plan.get('calculationQuote') or any(term in outside for term in terms)
                or re.search(r'对比|比较|分别|各自|哪个更', outside)):
            return None
        corrected.append(targets[0]['id'])
        accepted = (request, terms, form_names)
    return corrected[0] if len(identities) == 1 and len(corrected) == 1 else None


def _comparison_dimensions(draft):
    """Resolve the native all-target selector and individually scoped VALUES to the same per-item scope."""
    ids = [target['id'] for target in draft.get('targets', ())]
    selected = {i: set() for i in ids}
    for scope in draft.get('dimensionScopes', ()):
        selector = scope.get('selector') or {}
        dimension = scope.get('dimensionHint')
        if (set(scope) - {'id', 'dimensionHint', 'selector', 'sourceText', 'targetIds'}
                or set(selector) != {'type', 'members'} or selector['type'] != 'VALUES'
                or not dimension or not selector['members']):
            return None
        for i in scope.get('targetIds') or ids:
            if i not in selected:
                return None
            selected[i].add((dimension, tuple(sorted(selector['members']))))
    return selected


def _resolved_form_scope(scope, data):
    """A chosen catalog form is equivalent to its name only when the returned rows prove that binding."""
    bindings = scope.get('bindings') or []
    if len(bindings) != 1 or bindings[0].get('modelCode') != 'BUDGET_FORM_TEMPLATE':
        return scope
    binding = bindings[0]
    form = binding.get('text')
    results = data.get('resultSets') or []
    if not form or not results or any((r.get('context') or {}).get('formName') != form for r in results):
        return scope
    origins = {o.get('originId'): o.get('formCode') for o in data.get('origins', ())}
    rows = [row for result in results for row in result.get('rows', ())]
    if not rows or any(not row.get('originRefs') for row in rows):
        return scope
    codes = {origins.get(ref) for row in rows for ref in row['originRefs']}
    if len(codes) != 1 or None in codes or not binding.get('candidateId', '').endswith('/BUDGET_FORM_TEMPLATE/' + codes.pop()):
        return scope
    if scope.get('formNames') and scope['formNames'] != [form]:
        return scope
    return {**{k:v for k,v in scope.items() if k != 'bindings'}, 'formNames':[form]}


def _replacement_targets(original, corrected, data=None):
    """Bind an independently retried lookup by its business conditions, never its generated target IDs."""
    from .budget_period_selection import remove_repeated_period_condition
    def signature(request, resolved=None):
        request = deepcopy(request)
        remove_repeated_period_condition(request)
        draft = request.get('intentDraft') or {}
        dimensions = _comparison_dimensions(draft)
        if (dimensions is None or not dimensions or set(draft) - {'targets','sharedConditions','relations','dimensionScopes'}
                or any(r.get('type') != 'COMPARE' for r in draft.get('relations', ()))):
            return None
        def phrases(values):
            return tuple(sorted(v['text'].strip().removeprefix('《').removesuffix('》') for v in values))
        targets = {}
        for target in draft.get('targets', ()):
            terms = target.get('businessPhrases') or []
            identity = (phrases(terms), tuple(sorted(dimensions[target['id']])),
                        digest({k:v for k,v in target.items() if k not in ('id','businessPhrases')}))
            if not terms or identity in targets:
                return None
            targets[identity] = target['id']
        fixed = {k:v for k,v in request.items() if k not in ('intentDraft','basis','selection','requestId')}
        fixed.update(basis=request.get('basis') or {'kind':'INTENT'}, selection=request.get('selection','CELLS'))
        if resolved and fixed.get('scope'):
            fixed['scope'] = _resolved_form_scope(fixed['scope'], resolved)
        common = set.intersection(*dimensions.values())
        bound_members = {value for _, members in common for value in members}
        shared = [phrase for phrase in phrases(draft.get('sharedConditions', ())) if phrase not in bound_members]
        return digest([fixed, shared]), targets
    old, new = signature(original), signature(corrected, data)
    if old and new and old[0] == new[0] and old[1].keys() == new[1].keys():
        return {new[1][key]: value for key,value in old[1].items()}
    return {}


def matching_sources(turn, plan):
    """Accept only calls actually issued for these items, or their proven target-bound recoveries."""
    from .budget_period_selection import delivery_order_verified
    from .query_empty_result import business_outcome, incomplete_result_rows
    from .adapters.budget_v2 import receipt_from_capture
    store, owner = turn.service.store, turn.service.owner
    items = {i['id']: i for i in plan['items']}
    registered = {ref: tuple(run['items']) for run in plan.get('runs', []) for ref in run['refs']}
    failures = {}
    failed_requests = {}
    matched, complete_items, ambiguous = {}, set(), set()
    for ref in dict.fromkeys([*registered, *turn.state.get('queryCaptureRefs', [])]):
        cap = store.get_capture(owner, ref)
        if cap.get('originalToolName') != 'execute_budget_query' or cap.get('turnKey') != turn.state['turnKey']:
            continue
        request = cap['request']
        if request.get('question') != turn.state['request']:
            continue
        try:
            raw = turn.service.sources.for_capture(cap).raw_receipt(cap['response'])
        except AnalysisError:
            continue
        context = raw.get('context') or {}
        snapshot = tuple(context.get(k) for k in ('sourceId', 'snapshotId', 'schemaHash'))
        key = (cap.get('connectionFingerprint'), raw.get('querySessionId'), context.get('contextId'), snapshot)
        ids = registered.get(ref)
        aliases = {}
        if not ids:
            if not all(key):
                continue
            owners = {failures.get((*key, b.get('recoveryExecutionId'))) for b in request.get('scope', {}).get('bindings', [])}
            owners.discard(None)
            if len(owners) == 1:
                ids = owners.pop()
            elif not owners and raw.get('status') == 'SUCCEEDED':
                matches = {tuple(sorted(mapping.items())) for previous in failed_requests.get(key, ())
                           if (mapping := _replacement_targets(previous, request, raw.get('data')))}
                if len(matches) == 1:
                    aliases = dict(matches.pop())
                    ids = tuple(aliases.values())
            if not ids:
                continue
        if raw.get('status') in ('FAILED', 'PARTIAL'):
            if all(key) and raw.get('executionId'):
                failures[(*key, raw['executionId'])] = ids
                if ref in registered and raw.get('status') == 'FAILED':
                    failed_requests.setdefault(key, []).append(request)
        data = raw.get('data') or {}
        if data.get('purpose') != 'QUERY' or data.get('selection', 'CELLS') != 'CELLS' or not data.get('resultSets'):
            continue
        complete = raw.get('status') == 'SUCCEEDED' and data.get('complete') is True and not data.get('unresolvedGroups')
        period_complete = False
        if not complete and raw.get('status') == 'PARTIAL' and not data.get('valueFilter'):
            from .budget_period_selection import verified_partial_periods
            try:
                period_complete = verified_partial_periods(raw, require_completed_reads=True)
            except AnalysisError:
                continue
        complete = complete or period_complete
        missing = set()
        scoped_read_failure = False
        mapped = {t['id']: t.get('logicalTargetId') or t['id'] for t in data.get('targets', [])}
        if aliases:
            mapped = {k: aliases.get(v, v) for k,v in mapped.items()}
        if complete:
            if (not period_complete and business_outcome(data) not in (None, 'ROWS_RETURNED', 'NO_DATA')) or incomplete_result_rows(data):
                continue
        elif raw.get('status') == 'PARTIAL' and data.get('unresolvedGroups') and not data.get('valueFilter'):
            for issue in data['unresolvedGroups']:
                detail = issue.get('diagnostics') or {}
                if issue.get('code') in ('TARGET_DISCOVERY_UNRESOLVED', 'DIMENSION_SCOPE_UNRESOLVED'):
                    missing.add(detail.get('logicalTargetId'))
                elif affected := detail.get('failedAmountTargetIds'):
                    scoped_read_failure = True
                    missing.update(mapped.get(i) for i in affected)
                else:
                    missing.add(None)
            if not missing <= set(ids) or incomplete_result_rows(data):
                continue
        else:
            continue
        if not delivery_order_verified(data, (turn.state.get('queryIntent') or {}).get('order')):
            continue
        frozen = len(ids) == 1 and items[ids[0]].get('sourceRef')
        if frozen:
            if (request.get('basis') or {}).get('kind') != 'FACTS' or ref not in registered or not complete:
                continue
        else:
            observed = {mapped.get(rs.get('targetId')) for rs in data['resultSets']}
            if not (set(ids) - missing <= observed <= set(ids)) or not set(mapped.values()) <= set(ids):
                continue
        try:
            verified = receipt_from_capture(cap)
        except AnalysisError:
            continue
        for item_id in (i for i in ids if i not in missing):
            result_sets = verified['data']['resultSets']
            indices = [i for i, rs in enumerate(result_sets) if frozen or mapped.get(rs.get('targetId')) == item_id]
            selected = [result_sets[i] for i in indices]
            if not selected or incomplete_result_rows({'resultSets': selected}) or (not complete and item_id in matched):
                continue
            if scoped_read_failure and any(not rs['rows'] or any(row.get('valueState') not in ('PRESENT', 'NULL', 'NO_DATA')
                    or not row.get('originRefs') for row in rs['rows']) for rs in selected):
                continue
            annual = items[item_id].get('annualValueYear')
            if annual and any(_calendar_group(g) for g in request.get('groupBy', [])):
                from .period_trends import observed_period
                if not all(any(observed_period(row) == f'{annual}N0001' for row in rs['rows']) for rs in selected):
                    continue
            defaults = items[item_id].get('expectedDefaults')
            if defaults and any(not rs['rows'] or any(
                    any(row.get('dimensions', {}).get(k) != v for k, v in defaults.items()) for row in rs['rows'])
                    for rs in selected):
                continue
            if item_id in complete_items and matched[item_id].capture_ref != ref:
                ambiguous.add(item_id)
                continue
            if complete:
                complete_items.add(item_id)
            row_count = sum(len(rs['rows']) for rs in selected)
            sliced = {**verified['data'], 'complete': True, 'unresolvedGroups': [], 'resultSets': selected,
                      'summary': {**(data.get('summary') or {}), 'rowCount': row_count, 'resultSetCount': len(selected)}}
            if not complete or period_complete:
                sliced['failureSummary'] = {'outcome': 'ROWS_RETURNED' if row_count else 'NO_DATA'}
            matched[item_id] = ComparisonSource(ref, verified, {**verified, 'status': 'SUCCEEDED', 'data': sliced},
                                                frozenset(indices))
    return {item: source for item, source in matched.items() if item not in ambiguous}

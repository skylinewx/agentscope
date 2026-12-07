"""Bind a current business reference to archived sources owned by this conversation."""
import re
from copy import deepcopy
from .models import AnalysisError
from .query_lineage import original_request


def whole_table_requery(turn, references, intent, objectives=None):
    """Recover a complete, single native table query only when the replay keeps its scope."""
    if len(references) != 1 or references[0]['use'] != 'REQUERY':
        return None
    ref = references[0]
    if ref.get('role', 'PRIMARY') != 'PRIMARY' or ref['mention'].strip() != turn.state['request'].strip():
        return None
    context = next((c for c in turn.state.get('businessContexts', []) if c['contextRef'] == ref['contextRef']), {})
    previous = context.get('intent', {})
    if context.get('status') != 'DIRECT' or any(previous.get(k) != v for k, v in intent.items() if k != 'metric'):
        return None
    metric = intent.get('metric')
    if metric and metric != previous.get('metric'):
        before, found, after = (previous.get('metric') or '').partition(metric)
        if not found or any(term and term not in ref['mention'] for term in (before, after)):
            return None
    selections = context.get('subjectScope', {}).get('selections', [])
    captures = {s.get('captureRef') for s in selections}
    if len(captures) != 1 or any(not s.get('batchId') or s.get('role', 'PRIMARY') != 'PRIMARY' for s in selections):
        return None
    try:
        capture = turn.service.store.get_capture(turn.service.owner, next(iter(captures)))
    except AnalysisError as error:
        if error.code == 'NOT_FOUND':
            return None
        raise
    request = capture.get('request') or {}
    if (capture.get('originalToolName') != 'execute_budget_query' or request.get('purpose') != 'QUERY'
            or not request.get('intentDraft') or (request.get('basis') or {}).get('kind', 'INTENT') != 'INTENT'
            or (request.get('scope') or {}).get('bindings')):
        return None
    # A full-turn reference can still contain a new qualifier. Only automate a
    # plain repeat of the original business target; other follow-ups use normal resolution.
    repeat = re.fullmatch(r'\s*(?:请|麻烦)?\s*(?:再(?:次)?|重新|重复)(?:查询|查看|查|看)(?:一下|下)?(.*?)\s*[。？！!?]?\s*', ref['mention'])
    targets = request['intentDraft'].get('targets') or []
    if not repeat or len(targets) != 1:
        return None
    def business_text(value):
        return re.sub(r'[\s《》“”]', '', value or '')
    phrases = [business_text(p.get('text')) for p in targets[0].get('businessPhrases', []) if p.get('text')]
    original_names = [previous.get('metric'), *phrases]
    subject = business_text(repeat[1])
    names = {business_text(v) for v in original_names if v}
    same_spelling = subject in business_text(context.get('request')) and subject.replace('的', '') in names
    # The native target may store the product and the business metric as separate phrases.
    phrase_pattern = '的?'.join(re.escape(p) for p in phrases)
    original_question = business_text(context.get('request'))
    same_target = (len(phrases) > 1 and re.fullmatch(phrase_pattern, subject)
                   and re.search(phrase_pattern, original_question))
    if subject and subject not in names and not same_spelling and not same_target:
        return None
    receipt = turn.service.sources.for_capture(capture).raw_receipt(capture['response'])
    if receipt.get('status') != 'SUCCEEDED':
        return None
    from .query_lineage import selected_business_rows
    rows = [row for result in receipt.get('data', {}).get('resultSets', []) for row in result.get('rows', [])]
    if len({r['measureCode'] for r in rows if r.get('measureCode')}) < 2:
        return None
    if objectives:
        from .business_tables import measure_label
        columns = {measure_label(row) for row in rows if row.get('measureCode')}
        if not isinstance(objectives, list) or not all(
            isinstance(item, dict) and item.get('capability') == 'VALUES' and item.get('role', 'PRIMARY') == 'PRIMARY'
            and set(item) <= {'capability', 'role', 'subjectText', 'question'}
            and isinstance(item.get('subjectText'), str) and item['subjectText'] in columns
            and item['subjectText'] not in ref['mention'] for item in objectives
        ):
            return None
    selected = {row['factId'] for s in selections for _, matched in selected_business_rows(receipt, s) for row in matched}
    if selected != {row['factId'] for row in rows}:
        return None
    args = {k: deepcopy(request[k]) for k in ('contractVersion','purpose','intentDraft','scope','groupBy','selection')
            if k in request}
    return capture, args, previous.get('metric')


def execution_view(turn, context_ref):
    record = next((r for r in turn.state.get('businessContexts', []) if r['contextRef'] == context_ref), None)
    if record is None:
        raise AnalysisError('UNKNOWN_BUSINESS_CONTEXT', '请从本会话的 contexts 目录选择执行记录。')
    steps = []
    for ref in record.get('executionCaptureRefs', record.get('captureRefs', [])):
        try:
            capture = turn.service.store.get_capture(turn.service.owner, ref)
        except AnalysisError as error:
            if error.code == 'NOT_FOUND':
                steps.append({'captureRef': ref, 'status': 'EXPIRED'})
                continue
            raise
        if capture.get('turnKey') != record.get('turnKey'):
            continue
        try:
            receipt = turn.service.sources.for_capture(capture).raw_receipt(capture['response'])
        except AnalysisError as error:
            steps.append({'captureRef': ref, 'tool': capture.get('originalToolName'),
                          'status': capture.get('captureState'), 'error': {'code': error.code, 'message': str(error)}})
            continue
        if not isinstance(receipt, dict):
            steps.append({'captureRef': ref, 'tool': capture.get('originalToolName'), 'status': capture.get('captureState')})
            continue
        data = receipt.get('data') or {}
        is_budget = capture.get('originalToolName') == 'execute_budget_query'
        effective = original_request(capture, receipt) if is_budget else {}
        step = {'tool': capture.get('originalToolName'), 'status': receipt.get('status'), 'captureRef': ref}
        if isinstance(receipt.get('error'), dict):
            step['error'] = {k: v for k, v in receipt['error'].items() if k in ('code', 'message')}
        if is_budget:
            step['conditions'] = {k: effective[k] for k in ('scope', 'groupBy') if effective.get(k)}
            draft = effective.get('intentDraft') or {}
            step['conditions'].update({k: draft[k] for k in ('targets', 'dimensionScopes', 'valueFilter', 'sharedConditions') if draft.get(k)})
            step['results'] = []
            for result in data.get('resultSets', []):
                context = result.get('context') or {}
                target = context.get('target') or {}
                step['results'].append({'task': context.get('taskName') or target.get('taskName'),
                    'form': context.get('formName') or target.get('formName'),
                    'period': context.get('period') or list(dict.fromkeys(row['dataPeriod'] for row in result.get('rows', [])
                                                                         if isinstance(row.get('dataPeriod'), str))),
                    'returnedRows': len(result.get('rows', [])), 'status': result.get('status')})
        steps.append(step)
    return {'view': 'EXECUTION', 'contextRef': context_ref, 'question': record.get('request'),
            'deliveryStatus': record.get('status'), 'steps': steps,
            'recordedFailures': record.get('toolFailures', []),
            'coverage': '仅列原轮已保存的步骤。' if steps else '原轮未保存可读取的执行步骤。'}


def trace_markdown(view):
    from .business_tables import encode
    def display(value):
        return (encode(value) if isinstance(value, (list, dict)) else str(value or '')).replace('|', '\\|').replace('\n', ' ')
    lines = [f"原问：{view['question']}", f"原轮交付状态：{view['deliveryStatus']}。{view['coverage']}"]
    for step in view['steps']:
        lines.append(' · '.join(filter(None, (step.get('tool'), step.get('status'), step.get('captureRef')))))
        if step.get('error'):
            lines.append(display(step['error']))
        if step.get('conditions'):
            lines.append('执行条件 ' + display(step['conditions']))
        if step.get('results'):
            rows = ['| 任务 | 表样 | 数据时期 | 回执状态 | 本页行数 |', '|---|---|---|---|---:|']
            for row in step['results']:
                rows.append(f"| {display(row['task'])} | {display(row['form'])} | {display(row['period'])} | {display(row['status'])} | {row['returnedRows']} |")
            lines.append('\n'.join(rows))
    if view['recordedFailures']:
        lines.append('原轮失败回执 ' + display(view['recordedFailures']))
    return '\n\n'.join(lines)


def _report_context(state, mention, chosen):
    """A published link or a selected continuation identifies a report in this conversation."""
    from .delivery import MANIFEST, REFERENCE
    records = [c for c in state.get('businessContexts', []) if c.get('analysisRef')]
    question = state.get('request', '')
    links = {f'{m[1]}:{m[2]}' for pattern in (MANIFEST, REFERENCE) for m in pattern.finditer(question)}
    if len(links) == 1:
        matches = [c for c in records if c['analysisRef'] in links]
        if chosen and any(c['contextRef'] == chosen for c in matches):
            return chosen
        if matches:
            return matches[-1]['contextRef']
        raise AnalysisError('HISTORY_CONTEXT_SELECTION', '当前会话的报告目录里没有这个版本。',
                            {'analysisRef': next(iter(links))})
    active = next((c for c in records if c['contextRef'] == state.get('activeBusinessContextRef')
                   and c.get('kind') == 'DELIVERED'), None)
    if (not links and active and re.search(r'刚才|刚刚|最新|上(?:一轮|一问|次交付)', mention)
            and not re.search(r'修订前|修改前|原稿|初稿|旧版|第[一二三四五六七八九十\d]+版', question)):
        family = active['analysisRef'].partition(':')[0]
        candidates = [c for c in records if not chosen or c['contextRef'] == chosen]
        if candidates and all(c['analysisRef'].partition(':')[0] == family for c in candidates):
            return active['contextRef']
    return chosen


def bind(turn, references, *, declaration_context=None):
    from . import source_views
    from .conversation_context import immediate_result
    if not isinstance(references, list) or not 1 <= len(references) <= 20:
        raise AnalysisError('INVALID_HISTORY_REFERENCE', 'references 包含一至二十项本轮明确指向的用途。')
    contexts = turn.state.get('businessContexts', [])
    bound = []
    for ref in references:
        if not isinstance(ref, dict):
            raise AnalysisError('INVALID_HISTORY_REFERENCE', '每项填写 use 和本轮指代原词 mention。')
        use, mention = ref.get('use'), ref.get('mention')
        if (use not in ('FACTS', 'MEMBERS', 'FORM', 'TASK', 'QUERY_TRACE', 'REPORT', 'REQUERY') or not isinstance(mention, str)
                or not mention.strip() or mention not in turn.state['request']):
            raise AnalysisError('INVALID_HISTORY_REFERENCE', 'mention 使用本轮原话中的指代短语，use 说明要使用什么。')
        # A selected conversation context still needs its actual source(s) resolved below.
        if (ref.get('sourceRef') and ref.get('contextRef') in (None, ref['sourceRef'])
                and any(c['contextRef'] == ref['sourceRef'] for c in contexts)):
            ref = dict(ref)
            ref['contextRef'] = ref.pop('sourceRef')
        nearest = immediate_result(turn.state) if use in ('FACTS', 'MEMBERS') else None
        if use == 'REPORT':
            chosen = ref.get('contextRef')
            if not chosen and isinstance(declaration_context, dict) and declaration_context.get('mode') == 'CONTINUE':
                selected_refs = declaration_context.get('contextRefs')
                if isinstance(selected_refs, list) and len(selected_refs) == 1:
                    chosen = selected_refs[0]
            selected = _report_context(turn.state, mention, chosen)
            if selected and chosen not in (None, selected):
                raise AnalysisError('FOLLOWUP_CONTEXT_MISMATCH', '本轮引用的报告版本对应另一条已交付的上下文。',
                                    {'contextRef': selected})
            if selected:
                ref = {**ref, 'contextRef': selected}
        if nearest and ref.get('contextRef') not in (None, nearest):
            raise AnalysisError('FOLLOWUP_CONTEXT_MISMATCH', '本轮所指数据来自最近一次交付，请选择对应来源。',
                                {'contextRef': nearest})
        candidates = [c for c in contexts if (not ref.get('contextRef') or c['contextRef'] == ref['contextRef'])
                      and (not nearest or c['contextRef'] == nearest)
                      and (use != 'REPORT' or c.get('analysisRef'))
                      and (use not in ('FACTS', 'MEMBERS', 'FORM', 'TASK') or c.get('kind') == 'DELIVERED')]
        if ref.get('sourceRef') and use in ('FACTS', 'MEMBERS', 'FORM', 'TASK') and not ref.get('contextRef'):
            source = turn.service.store.get_source_view(turn.service.owner, ref['sourceRef'])
            capture_ref = source['selection']['captureRef']
            candidates = [c for c in candidates if capture_ref in c.get('captureRefs', [])
                          or any(item.get('captureRef') == capture_ref for item in c.get('subjectScope', {}).get('selections', []))]
            if len(candidates) > 1:
                identical = [c for c in candidates if any(item.get('sourceRef') == ref['sourceRef']
                             for item in c.get('adoptedInputs', []))]
                if identical:
                    candidates = identical
                    original = [c for c in identical if c.get('turnKey') == source.get('turnKey')]
                    if len(original) == 1:
                        candidates = original
        if len(candidates) > 1 and not ref.get('contextRef'):
            # A pronoun may have occurred in an unrelated earlier request as well.
            # Only an explicit quote of the whole source question settles this tie.
            literal = [c for c in candidates if c.get('request') and c['request'].strip() == mention.strip()]
            if len(literal) == 1:
                candidates = literal
        if len(candidates) != 1:
            message = ('根据原问与粒度选择 contextRef 后重交本轮声明。更多候选见 AnalysisTask(action=contexts)。'
                       if candidates else '本会话没有与此引用及用途匹配的已存记录。可查看 contexts 核对来源；需要新的业务数据时按本轮条件查询。')
            raise AnalysisError('HISTORY_CONTEXT_SELECTION', message,
                {'use': use, 'total': len(candidates), 'candidates': [
                    {k: c.get(k) for k in ('contextRef', 'request', 'status', 'intent', 'analysisRef') if c.get(k) is not None}
                    for c in reversed(candidates[-6:])]})
        context = candidates[0]
        item = {'use': use, 'mention': mention, 'contextRef': context['contextRef'], 'role': ref.get('role', 'PRIMARY')}
        if use in ('FACTS', 'MEMBERS'):
            directory = source_views.directory(turn, limit=6, context_refs=[context['contextRef']], source_ref=ref.get('sourceRef'))
            if directory['total'] == 1:
                item['sourceRef'] = directory['sources'][0]['sourceRef']
            else:
                raise AnalysisError('HISTORY_SOURCE_SELECTION', '此上下文包含多个来源或没有可采用的来源。按所需粒度选择 sourceRef，或重新取数。',
                    {'contextRef': context['contextRef'], 'candidates': directory['markdown']})
        elif use in ('FORM', 'TASK'):
            paths = source_views.directory(turn, context_refs=[context['contextRef']],
                                          source_ref=ref.get('sourceRef'), scope_kind=use)
            matching = [path for path in paths if not ref.get('sourceCode') or path['code'] == ref['sourceCode']]
            if len(matching) != 1:
                raise AnalysisError('HISTORY_SCOPE_SELECTION', '按本轮所指任务或表样选择实际 sourceRef 与 sourceCode。更多来源可在 sources 目录查看。',
                                    {'contextRef': context['contextRef'], 'total': len(paths), 'candidates': paths[:12]})
            item.update(matching[0])
        elif use == 'REPORT':
            item['analysisRef'] = context['analysisRef']
        bound.append(item)
    return bound


def _fact_path_matches(turn, view, basis, field, code):
    """Omit an inherited assertion only when the selected archived facts attest it."""
    if basis.get('kind') != 'FACTS' or not (source := basis.get('source')):
        return False
    capture = turn.service.store.get_capture(turn.service.owner, view['selection']['captureRef'])
    receipt = turn.service.sources.for_capture(capture).raw_receipt(capture['response'])
    if source['executionId'] != receipt.get('executionId'):
        return False
    data = receipt.get('data') or {}
    sets = [s for s in data.get('resultSets', ()) if s['resultSetId'] == source['resultSetId']]
    if len(sets) != 1:
        return False
    table = sets[0]
    target_code = table.get('context', {}).get('target', {}).get(field + 'Code')
    ids = set(source['factIds'])
    rows = [row for row in table.get('rows', ()) if row['factId'] in ids]
    if len(rows) != len(ids) or (not rows and table.get('rows')):
        return False
    origins = {o['originId']: o for o in data.get('origins', ())}
    return target_code == code and all(origins.get(ref, {}).get(field + 'Code', target_code) == code
                                      for row in rows for ref in row.get('originRefs', ()))


def apply_source_paths(turn, origin, request, role):
    """Fix only the requested part of the source identity on the same connection."""
    paths = [item for item in turn.state.get('historyReferences', [])
             if item['use'] in ('FORM', 'TASK') and item.get('role', 'PRIMARY') == role]
    terms = []
    for use, field in (('FORM', 'form'), ('TASK', 'task')):
        selected = [item for item in paths if item['use'] == use]
        if not selected:
            continue
        for item in selected:
            source = turn.service.store.get_source_view(turn.service.owner, item['sourceRef'])
            if any(origin.get(key) != value for key, value in source['sourceIdentity'].items()):
                raise AnalysisError('SOURCE_CONNECTION_MISMATCH', '已选择的历史表样或任务属于另一预算连接。')
        scope = request.get('scope') or {}
        codes = list(dict.fromkeys(item['code'] for item in selected))
        names = {item['name'] for item in selected}
        if (scope.get(field+'Codes') and set(scope[field+'Codes']) != set(codes)
                or scope.get(field+'Names') and set(scope[field+'Names']) != names):
            raise AnalysisError('HISTORY_SCOPE_CONFLICT', '本次填写的范围与已选历史来源不一致。使用已选来源可省略重复的名称和编码。',
                                {'field': field, 'selectedNames': sorted(names)})
        if len(selected) == 1 and _fact_path_matches(turn, source, request.get('basis') or {}, field, codes[0]):
            scope.pop(field+'Codes', None)
            scope.pop(field+'Names', None)
        else:
            request.setdefault('scope', {})[field+'Codes'] = codes
        terms.extend([*codes, *sorted(names)])
    return terms

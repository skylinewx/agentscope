"""Summarize the actual scope of a successful receipt without selecting a comparison."""
from .business_tables import actual_periods
from .dimension_display import hidden_dimensions


def receipt_coverage(receipt):
    summaries = []
    for result in (receipt.get('data') or {}).get('resultSets', []) if receipt.get('status') == 'SUCCEEDED' else ():
        context = result.get('context') or {}
        hidden = hidden_dimensions(context)
        groups = {}
        for row in result.get('rows') or []:
            dims, names = row.get('dimensions') or {}, row.get('dimensionNames') or {}
            scene = '' if 'MD_SCENE' in hidden else names.get('MD_SCENE') or ''
            org = '' if 'MD_ORG' in hidden else names.get('MD_ORG') or ''
            # Derived cell titles often append period and scenario; their actual member names are already separate.
            omitted = {names.get(k) for k in hidden | {'DATATIME', 'MD_SCENE'} if names.get(k)}
            title = ' / '.join(part for part in (row.get('title') or '').split('_') if part and part not in omitted)
            key = title, scene
            group = groups.setdefault(key, {'periods': {}, 'orgs': set(), 'count': 0, 'present': 0})
            group['count'] += 1
            group['present'] += row.get('valueState') == 'PRESENT'
            if org:
                group['orgs'].add(org)
            if 'DATATIME' not in hidden and (period := row.get('dataPeriod') or dims.get('DATATIME')):
                group['periods'][period] = {'dataPeriod': period}
        for (label, scene), group in groups.items():
            orgs = group['orgs']
            text = [context.get('formName'), label, scene, '、'.join(sorted(orgs)) if len(orgs) <= 2 else f'{len(orgs)}个机构',
                    actual_periods(group['periods'].values()), f"{group['count']}条，其中{group['present']}条有值"]
            summaries.append(' · '.join(str(part) for part in text if part))
        if not groups:
            summaries.append((context.get('formName') or '查询结果') + ' · 0条')
    return summaries[:5] + ([f'另有{len(summaries) - 5}组，完整记录保存在原结果中'] if len(summaries) > 5 else [])


def context_material(state):
    rows = []
    for context in reversed(state.get('businessContexts', [])):
        if summary := context.get('receiptCoverage'):
            rows.append(context['contextRef'] + '　' + context.get('request', '')[:100] + '\n' + '\n'.join(summary))
            if len(rows) == 4:
                break
    return '\n\n'.join(rows)


def preceding_failed_requests(state):
    """Expose user-specified scope across failed reads without adopting a result."""
    history = state.get('businessContexts') or []
    selected = state.get('selectedContextRefs') or []
    if not history or state.get('followupContext', {}).get('mode') == 'NEW':
        return []
    if selected and history[-1]['contextRef'] not in selected:
        return []
    requests = []
    for record in reversed(history[-4:]):
        if (record.get('receiptCoverage') or record.get('analysisRef') or not record.get('toolFailures')
                or not record.get('request')):
            break
        requests.append({'contextRef': record['contextRef'], 'request': record['request'][:700]})
    return list(reversed(requests))


def requested_scope_terms(state, request, changed, released):
    """Give the native lookup exact user wording for an attempted, still-requested scope."""
    history = preceding_failed_requests(state)
    if not history:
        return []
    from .budget_period_selection import literal_month_range
    scope = request.get('scope') or {}
    draft = request.get('intentDraft') or {}
    targets = draft.get('targets', [])
    texts = [row['request'] for row in history]
    candidates = []
    for key, role in (('formNames','form'), ('taskNames','task')):
        if role not in changed:
            candidates.extend(scope.get(key, []))
    if not changed.intersection({'form','task'}):
        candidates.extend(b.get('text') for b in scope.get('bindings', []))
    if 'population' not in changed:
        for dimension in draft.get('dimensionScopes', []):
            selector = dimension.get('selector') or {}
            candidates.extend(selector.get('members', []))
            candidates.append(selector.get('rootText'))
    if not changed.intersection({'metric','scenario','population','form','task'}):
        candidates.extend(p.get('text') for p in draft.get('sharedConditions', []))
        candidates.extend(p.get('text') for t in targets for p in t.get('businessPhrases', []))
    terms = [text for text in candidates if isinstance(text, str) and text and text not in released
             and any(text in original for original in texts)]
    if 'period' not in changed and scope.get('periodRequest'):
        # A failed request can explain a quoted interval, never the amount inside it.
        # Require agreement with both the user's preceding words and the submitted native range.
        for target in targets:
            caption = target.get('periodText')
            if caption and literal_month_range(caption, texts[-1]) == scope['periodRequest']:
                terms.append(caption)
    return list(dict.fromkeys(terms))

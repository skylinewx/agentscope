"""复用宿主对冻结页面的真实观察，避免把动态占位符当作最终展示。"""
from .models import AnalysisError

TEXT_LIMIT = 262144


def bound_markdown(document, partial_reason):
    """Resolve the same frozen display values used by the published page."""
    import json
    from .free_document import PARTIAL_SLOT, SLOT
    markdown = document['markdown']
    if not SLOT.search(markdown):
        return markdown
    marker = '<script id="analysis-host-data" type="application/json">'
    frame_text = document.get('html', '').partition(marker)[2]
    values = json.loads(frame_text.split('</script>', 1)[0])['values'] if frame_text else {}
    def display(match):
        if match[1] == PARTIAL_SLOT:
            return str(partial_reason or match[0])
        return str(values[match[1]]['display']) if match[1] in values else match[0]
    return SLOT.sub(display, markdown)


def conclusion_excerpt(artifact):
    """Copy a complete business conclusion from the reviewed Markdown for chat delivery."""
    import re
    from collections import Counter
    from decimal import Decimal
    from .document_data import selected_budget_actual
    from .free_document import SLOT
    from .models import NUMBER
    from .report_markdown import parser
    document = artifact.get('freeDocument') or {}
    if document.get('forecastExcerpt') and not artifact.get('partialReason'):
        return document['forecastExcerpt']
    if not document.get('markdown'):
        return ''
    tokens = parser().parse(bound_markdown(document, artifact.get('partialReason')))
    facts = {f['factId']: f for f in artifact.get('facts', []) if f.get('factId')}
    contexts = {c['sourceContextId']: c for c in artifact.get('sourceContexts', []) if c.get('sourceContextId')}
    _, pair = selected_budget_actual(artifact, facts, contexts)
    amounts = Counter(Decimal(str(f['value'])) for f in pair) if pair and all(
        NUMBER.fullmatch(str(f.get('value'))) for f in pair) else None
    named_summary = source_summary = ''
    partial_headings = []
    in_conclusion = False
    for index, token in enumerate(tokens):
        if token.type == 'heading_open' and token.level == 0:
            heading = tokens[index + 1].content.strip()
            if (artifact.get('partialReason') and token.tag in ('h2', 'h3') and len(heading) <= 160
                    and not SLOT.search(heading) and re.search(r'\d[\d,.]*\s*(?:元|%|％)|空值|无数据', heading)):
                partial_headings.append(heading)
            in_conclusion = bool(re.fullmatch(r'(?:[第（(]?[一二三四五六七八九十百\d.]+[节章）)、.\s]*)?'
                                              r'(?:核心结论|主要结论|分析结论|执行摘要|结论摘要|摘要|结论)'
                                              r'(?:[与及和].+)?', heading))
        if token.type != 'paragraph_open' or not (token.level == 0 or (
                token.level == 2 and tokens[index - 1].type == 'list_item_open')):
            continue
        inline = tokens[index + 1]
        if (inline.type != 'inline' or not 0 < len(inline.content) <= 480 or SLOT.search(inline.content)
                or any(child.type not in ('text', 'strong_open', 'strong_close', 'em_open', 'em_close',
                                          'softbreak', 'hardbreak') for child in inline.children or [])):
            continue
        if in_conclusion and not named_summary:
            named_summary = inline.content
        if amounts:
            numbers = re.findall(r'(?<![\d.,])[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\d.,])', inline.content)
            observed = Counter(Decimal(n.replace(',', '').replace('−', '-')) for n in numbers)
            if amounts <= observed:
                if '%' in inline.content or '％' in inline.content:
                    return inline.content
                source_summary = source_summary or inline.content
    return named_summary or source_summary or '\n\n'.join(partial_headings[:4])


def snapshot(text):
    """过长时明确未纳入正文，不用截断的前半页代表完整页面。"""
    return {'text': text if len(text) <= TEXT_LIMIT else '', 'complete': len(text) <= TEXT_LIMIT}


def validate_snapshot(value):
    if (not isinstance(value, dict) or set(value) != {'text', 'complete'}
            or not isinstance(value['text'], str) or len(value['text']) > TEXT_LIMIT
            or type(value['complete']) is not bool or not value['complete'] and value['text']):
        raise AnalysisError('INVALID_PREVIEW_CHECK', '宿主页面文字观察无效。')
    return dict(value)


def review_text(turn, artifact, source_text):
    """只接纳当前内容摘要、当前归属下的宿主实测；页面/人工上传内容不充当观察。"""
    document = artifact.get('freeDocument', {})
    read_checks = getattr(turn.service.store, 'document_checks', None)
    records = read_checks(turn.service.owner, artifact['analysisRef'], document['contentDigest']) if (
        callable(read_checks) and artifact.get('analysisRef') and document.get('contentDigest')) else []
    directions = {value['derivedId']: value['direction'] for value in artifact.get('derivedValues', [])
                  if value.get('operator') in ('SORT', 'RANK', 'DESCRIBE') and value.get('direction') in ('asc', 'desc')}
    texts, widths, measured = [], [], {}
    for record in records:
        observed = record.get('hostRenderedText', {})
        if (record.get('runner') not in ('headless-service', 'workspace-browser') or record.get('contentDigest') != document.get('contentDigest')
                or record.get('blocking') or observed.get('complete') is not True or not observed.get('text')):
            continue
        if observed['text'] not in texts:
            texts.append(observed['text'])
        widths.append(record['viewport']['width'])
        for order in record.get('orders', []):
            dataset = document.get('datasets', {}).get(order['key'], {})
            direction = directions.get(dataset.get('valueRef'))
            if order['status'] == 'PASS' and direction:
                measured[order['key']] = direction
    marker = '<script id="analysis-host-data" type="application/json">'
    trend_summary, payload = [], {}
    if (not texts or document.get('periodTrendRefs')) and marker in document.get('html', ''):
        import json
        payload = json.loads(document['html'].split(marker, 1)[1].split('</script>', 1)[0])
        from .document_coverage import reference
        charts = dict(payload.get('trends', {}))
        for dataset in payload.get('sets', {}).values():
            for node in dataset.get('nodes', []):
                if chart := node.get('periodTrend'):
                    charts[chart['trendRef']] = chart
        for key, chart in charts.items():
            checked = any(record.get('runner') in ('headless-service', 'workspace-browser')
                          and record.get('contentDigest') == document.get('contentDigest') and not record.get('blocking')
                          and reference(document, {'trendRef': key}) in (record.get('valueCoverage') or {}).get('charted', [])
                          for record in records)
            trend_summary.append({'metric': chart['metric'], 'unit': chart['unit'], 'series': len(chart['series']),
                                  'from': chart['periods'][0]['label'], 'to': chart['periods'][-1]['label'],
                                  'periods': len(chart['periods']), 'measured': checked,
                                  **({'comparison': '同期预算、实际并列，实际高于预算单独标示'} if chart.get('periodComparison') else {})})
    if not texts:
        result = {'documentText': source_text, 'documentTextBasis': 'STATIC_SOURCE',
                  'documentObservation': '尚无当前页面的完整实测文本；下列绑定内容是冻结业务数据，不能据此断言所有内容已在可见页面正确展示。'}
        if payload:
            result['documentBindingContent'] = {'values': payload['values'], 'sets': payload['sets']}
            result['documentTextBasis'] = 'STATIC_AND_BOUND_DATA'
        if trend_summary:
            result['documentTrends'] = trend_summary
        return result
    result = {'documentText': '\n\n'.join(texts), 'documentTextBasis': 'HOST_RENDERED',
              'documentTextViewports': widths}
    if measured:
        result['documentOrders'] = measured
    if trend_summary:
        result['documentTrends'] = trend_summary
    if document.get('markdown'):
        result.update(documentText=bound_markdown(document, artifact.get('partialReason')), documentTextBasis='VERIFIED_MARKDOWN',
                      documentFigures=document.get('figureSources', []),
                      appendixRows=(document.get('sourceTableCounts') or {}).get('rows', len(artifact.get('facts', []))),
                      appendixFacts=len(artifact.get('facts', [])))
        return result
    if source_text and source_text.split() != result['documentText'].split():
        # 源码文字用于检查隐藏/折叠分支的陈述，不能据其中占位符否定实测数值。
        result['documentSourceText'] = source_text
    return result

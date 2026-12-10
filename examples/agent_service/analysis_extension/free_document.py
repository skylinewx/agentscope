"""Model-authored documents bound to immutable analysis values, without a layout DSL."""
from __future__ import annotations

from copy import deepcopy
from html import escape
from html.parser import HTMLParser
import json
from pathlib import Path
import re

from .models import AnalysisError, digest
from .formatting import number_text, validate_number_format
from .validation import selected_value, executable_field, value_reference_details

DOCUMENT_VERSION = 'free-html-1'
MAX_SOURCE_BYTES = 512 * 1024
MAX_DOCUMENT_BYTES = 768 * 1024
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
       "img-src data:; font-src data:; connect-src 'none'; frame-src 'none'; "
       "object-src 'none'; base-uri 'none'; form-action 'none'")
KEY = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,63}')
SLOT = re.compile(r'\{\{([A-Za-z][A-Za-z0-9_-]{0,63})\}\}')
PARTIAL_SLOT = 'analysisPartialReason'


def fail(code, message, path='/document', **details):
    raise AnalysisError(code, message, {'path': path, **details})


def freeze_source(document, workspace):
    """Resolve a workspace file once. Repairs and final publication use this copy."""
    result = deepcopy(document)
    if len({'path', 'markdown', 'html'}.intersection(result)) != 1:
        fail('INVALID_DOCUMENT', '正文从 markdown、html 和工作区 path 中选择一项。')
    if 'path' not in result:
        return result
    if workspace is None:
        fail('DOCUMENT_WORKSPACE_REQUIRED', '当前宿主未提供可读取的展示工作区。', '/document/path')
    raw = result['path']
    if not isinstance(raw, str) or len(raw) > 1024 or '\\' in raw or ':' in raw or raw.startswith('/'):
        fail('INVALID_DOCUMENT_PATH', 'path 使用当前工作区内的相对 .md 或 .html 路径。', '/document/path')
    parts = raw.removeprefix('./').split('/')
    if any(p in ('', '.', '..') or p.endswith((' ', '.')) for p in parts) or not raw.lower().endswith(('.md', '.html')):
        fail('INVALID_DOCUMENT_PATH', 'path 使用当前工作区内的相对 .md 或 .html 路径，不允许父目录。', '/document/path')
    root = Path(workspace).resolve()
    candidate = root
    for part in parts:
        candidate /= part
        if candidate.is_symlink() or candidate.is_junction():
            fail('INVALID_DOCUMENT_PATH', '文档路径不能经过链接或重解析目录。', '/document/path')
    if not candidate.resolve().is_relative_to(root):
        fail('INVALID_DOCUMENT_PATH', '文档必须位于当前工作区。', '/document/path')
    try:
        with candidate.open('rb') as stream:
            content = stream.read(MAX_SOURCE_BYTES + 1)
        if len(content) > MAX_SOURCE_BYTES:
            fail('DOCUMENT_TOO_LARGE', '页面源文件超过 512 KiB，请精简页面。', '/document/path')
        result['markdown' if raw.lower().endswith('.md') else 'html'] = content.decode('utf-8-sig')
    except (OSError, UnicodeError) as exc:
        fail('DOCUMENT_READ_FAILED', '无法读取 UTF-8 报告草稿，请核对当前工作区路径。', '/document/path')
    result.pop('path')
    return result


class DocumentCheck(HTMLParser):
    """Check document boundaries and self-contained resources; never choose styling."""
    def __init__(self, source):
        super().__init__(convert_charrefs=False)
        self.source = source
        self.lines = source.splitlines(keepends=True)
        self.head_end = None
        self.body_end = None
        self.main_end = None
        self.summary_end = None
        self.section_summaries = []
        self.first_trend_start = None
        self.counts = {'html': 0, 'head': 0, 'body': 0}
        self.ids = set()
        self.scripts = 0
        self.raw_text = None
        self.text_slots = set()
        self.trend_refs = []

    def handle_data(self, data):
        keys = set(SLOT.findall(data))
        if keys and self.raw_text:
            fail('INVALID_DOCUMENT_BINDING', '占位符仅用于 HTML 文本；脚本使用 window.analysisData。', '/document/html')
        self.text_slots.update(keys)

    def source_offset(self):
        line, col = self.getpos()
        return sum(map(len, self.lines[:line-1])) + col

    def handle_endtag(self, tag):
        if tag == 'body':
            self.body_end = self.source_offset()
        elif tag == 'main':
            self.main_end = self.source_offset()
        elif tag == 'section' and self.section_summaries and self.section_summaries.pop():
            self.summary_end = self.source_offset()
        if tag == self.raw_text:
            self.raw_text = None

    def handle_comment(self, data):
        if SLOT.search(data) or data.startswith('analysis-static:'):
            fail('INVALID_DOCUMENT_BINDING', '数值占位符不能放在注释中。', '/document/html')

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_starttag(self, tag, attrs):
        if SLOT.search(self.get_starttag_text()):
            fail('INVALID_DOCUMENT_BINDING', '占位符仅用于 HTML 文本；图形属性通过 window.analysisData 设置。', '/document/html')
        if tag in ('script', 'style'):
            self.raw_text = tag
        pairs = dict(attrs)
        if tag == 'section':
            self.section_summaries.append(bool({'summary', 'conclusion'} &
                                               set(((pairs.get('class') or '') + ' ' + (pairs.get('id') or '')).split())))
        if 'data-analysis-trend' in pairs:
            if tag != 'div' or self.counts['body'] != 1 or self.raw_text:
                fail('INVALID_DOCUMENT_BINDING', '时期折线图放在正文的 div 容器内。', '/document/html')
            self.trend_refs.append(pairs['data-analysis-trend'] or '')
            if self.first_trend_start is None:
                self.first_trend_start = self.source_offset()
        if len(pairs) != len(attrs):
            fail('INVALID_DOCUMENT_HTML', '同一元素不能包含重复属性。', '/document/html')
        if tag in self.counts:
            self.counts[tag] += 1
        if tag == 'head':
            self.head_end = self.source_offset() + len(self.get_starttag_text())
        if tag in ('base', 'iframe', 'frame', 'frameset', 'object', 'embed', 'portal'):
            fail('DOCUMENT_EXTERNAL_CONTENT', f'页面不接受 {tag}；图形在当前文档内生成。', '/document/html')
        if tag == 'meta' and 'http-equiv' in pairs:
            fail('DOCUMENT_POLICY', '页面无需自带 http-equiv；隔离与资源策略由宿主提供。', '/document/html')
        if tag == 'script':
            self.scripts += 1
            if self.head_end is None or 'src' in pairs:
                fail('DOCUMENT_EXTERNAL_CONTENT', '脚本须为 head/body 内的内联脚本，不能加载外部脚本。', '/document/html')
        if tag == 'link':
            fail('DOCUMENT_EXTERNAL_CONTENT', '样式和字体使用文档内资源，不加载外部 link。', '/document/html')
        if 'id' in pairs:
            value = pairs['id']
            if value in self.ids or value in ('analysis-host-data', 'analysis-host-runtime'):
                fail('INVALID_DOCUMENT_HTML', '页面存在重复或宿主保留的 id。', '/document/html', elementId=value)
            self.ids.add(value)
        for attr, value in attrs:
            if attr in ('src', 'href', 'xlink:href', 'action', 'formaction', 'poster', 'srcset', 'ping'):
                value = (value or '').strip()
                local = attr in ('href', 'xlink:href') and value.startswith('#')
                image = tag == 'img' and attr == 'src' and value.startswith(('data:image/png;', 'data:image/jpeg;', 'data:image/webp;', 'data:image/gif;'))
                if not local and not image:
                    fail('DOCUMENT_EXTERNAL_CONTENT', '页面仅使用内部锚点、内联图形及内嵌图片。', '/document/html', attribute=attr)


def _check_magnitude_bindings(source, payload, path):
    """A signed difference cannot fill the magnitude in a 'spent less/more by' statement."""
    from .closeout_content import ReviewedParagraphs
    negative = {key: value['display'] for key, value in payload.items() if value.get('field') != 'unit'
                and re.fullmatch(r'[-−][\d,.]*[1-9][\d,.]*', str(value['display']))}
    if not negative:
        return
    reader = ReviewedParagraphs()
    reader.feed(source)
    reader.close()
    magnitude = re.compile(r'(?:比|较)[^。！？；，,\n{}]{1,32}?[多少](?:支出|支付|投入|花费|花|收|付|用)?(?:了)?\s*' + SLOT.pattern)
    for paragraph in reader.paragraphs:
        for match in magnitude.finditer(paragraph):
            key = match[1]
            if key in negative:
                fail('REPORT_DIFFERENCE_DIRECTION',
                     f'“{match[0]}”中的金额表示多出或少掉的幅度，但该绑定显示 {negative[key]}。'
                     '请说明差额的相减方向并保留原符号，或用已核对的正数表示相差多少。',
                     path, bindingKey=key, displayValue=negative[key], requiresSourceQuery=False)


def compile_document(artifact, document, *, service=None):
    if not isinstance(document, dict) or set(document) - {'title', 'markdown', 'html', 'bindings', 'datasets'} or ('markdown' in document) == ('html' in document):
        fail('INVALID_DOCUMENT', 'document 需要 title 和一份冻结的 Markdown 或 HTML 正文。')
    title, source = (document.get(k) for k in ('title', 'html'))
    bindings = document.get('bindings', [])
    if not isinstance(title, str) or not title.strip() or len(title) > 300:
        fail('INVALID_DOCUMENT', '页面需要简短的业务标题。', '/document/title')
    from .display_tables import display_facts
    from .allocation_evidence import estimate_notes, report_comparison_view, report_plan_refs, report_values
    artifact = {**artifact, 'facts': display_facts(artifact['facts'])}
    figures = []
    appendix_counts = {}
    selected = [v['derivedId'] for v in artifact.get('derivedValues', ()) if v.get('derivedId') and v.get('allocationEvidence')]
    if 'markdown' in document:
        from .report_markdown import compile_source
        source, specifications, figures = compile_source(artifact, document, appendix_counts)
        selected = report_plan_refs(artifact, figures, source if '|' in document['markdown'] else None)
    review_view, baselines = (report_comparison_view(service, artifact, selected=selected) if service is not None
                              else ({**artifact, 'derivedValues':report_values(artifact, selected)}, {}))
    turn = getattr(service, 'turn', None)
    if turn:
        from .forecast_delivery import verify_closing_sources
        verify_closing_sources(turn.state, artifact)
    history_grids, history_blocks = [], []
    if turn and (turn.state.get('allocationHistory') or baselines):
        from .allocation_history_display import report_historical_actuals, missing_history_tables
        history_grids = report_historical_actuals(service, review_view, baselines)
        if history_grids and isinstance(source, str):
            history_blocks = missing_history_tables(history_grids, source, turn.state.get('request', ''), bindings)
    notes = list(dict.fromkeys(note for value in review_view.get('derivedValues', [])
                               for note in estimate_notes(value.get('allocationEvidence') or {})))
    for value in review_view.get('derivedValues', ()):
        comparison = (value.get('allocationEvidence') or {}).get('comparison') or {}
        if comparison.get('baselineOrigin') == 'RECONSTRUCTED':
            note = f"本次按{comparison['historyPeriod']}的来源数据和同一套年度额度重建了历史版月表，两版差额以这张月表为基准。"
            if note not in notes:
                notes.append(note)
    if 'markdown' in document:
        additions = []
        forecast = turn.state.get('forecastFollowup') if turn else None
        if forecast:
            from .allocation_display import _ReportTables, _check_forecast_proposals
            from .forecast_delivery import brief
            reader = _ReportTables(visible_only=True)
            reader.feed(source)
            reader.close()
            if not _check_forecast_proposals(forecast, reader.tables):
                additions.append(brief(forecast, monthly=True))
        if notes and isinstance(document['markdown'], str) and document['markdown'].strip():
            # Keep the downloadable text and the rendered conclusion in agreement.
            lines = [re.sub(r'([\\`*_\[\]{}<>#|])', r'\\\1', note) for note in notes]
            extra = [line for line in lines if line not in document['markdown']]
            additions.extend(extra)
        if (turn and turn.state.get('allocationHistory')
                and any(v.get('allocationEvidence') for v in artifact.get('derivedValues', ()))):
            from .allocation_display import missing_plan_figures
            additions.extend(missing_plan_figures(review_view, source, figures))
        if additions or history_blocks:
            from .allocation_history_display import insert_history
            draft = insert_history(document['markdown'], history_grids, history_blocks)
            document = {**document, 'markdown': '\n\n'.join([draft.rstrip(), *additions])}
            source, specifications, figures = compile_source(artifact, document, appendix_counts)
        document = {**document, 'datasets': specifications}
    if not isinstance(source, str) or not source.strip():
        fail('INVALID_DOCUMENT', '页面 HTML 不能为空。', '/document/html')
    if len(source.encode('utf-8')) > MAX_SOURCE_BYTES:
        fail('DOCUMENT_TOO_LARGE', '页面源文件超过 512 KiB。', '/document/html')
    if not isinstance(bindings, list) or len(bindings) > 2000:
        fail('INVALID_DOCUMENT', 'bindings 最多 2000 个真实数值引用。', '/document/bindings')
    from .document_data import compile_datasets, fact_context
    datasets, dataset_refs = compile_datasets(artifact, document.get('datasets', []))
    from .document_formula_requirements import require_formula_datasets
    require_formula_datasets(artifact, datasets)
    known = {f['factId']: f for f in artifact['facts']}
    known.update({v['derivedId']: v for v in artifact['derivedValues']})
    payload, refs = {}, set()
    cell_indexes = {}
    for i, binding in enumerate(bindings):
        path = f'/document/bindings/{i}'
        if not isinstance(binding, dict) or set(binding) - {'key', 'valueRef', 'field', 'nodeRef', 'rowRef', 'column', 'format'}:
            fail('INVALID_DOCUMENT_BINDING', '使用数值绑定，或用 rowRef 和 column 定位已有计算表的数值。', path)
        key, ref = binding.get('key'), binding.get('valueRef')
        if not isinstance(key, str) or not KEY.fullmatch(key) or key in payload or key == PARTIAL_SLOT:
            fail('INVALID_DOCUMENT_BINDING', 'key 需要唯一的字母开头标识，最长 64 字符。', path+'/key')
        if not isinstance(ref, str) or ref not in known:
            fail('INVALID_VALUE_REF', '绑定必须引用当前版本的事实或计算结果。', path+'/valueRef')
        item = known[ref]
        if 'rowRef' in binding or 'column' in binding:
            if (not isinstance(binding.get('rowRef'), str) or not isinstance(binding.get('column'), str)
                    or 'field' in binding or 'nodeRef' in binding or item.get('calculationValidation') != 'PASS'
                    or item.get('outputKind') not in ('TABLE', 'CHART_DATA')):
                fail('INVALID_DOCUMENT_BINDING', '表格数值使用已成功计算的 valueRef、实际 rowRef 和 column。', path)
            if ref not in cell_indexes:
                from .business_dataset import table
                data = table(item['columns'], item['rows'], ref=ref)
                cell_indexes[ref] = ({row['rowRef']: row for row in data['rows']},
                                     {c['name']: c for c in data['columns'] if c.get('type') == 'DECIMAL_STRING'})
            rows, columns = cell_indexes[ref]
            row, column = rows.get(binding['rowRef']), columns.get(binding['column'])
            if row is None or column is None:
                fail('INVALID_DOCUMENT_BINDING', '在所选结果中按实际行引用和数值列名定位。', path,
                     numericColumns=list(columns), valueRef=ref)
            name = column['name']
            state = row['valueStates'][name]
            if state not in ('PRESENT', 'NO_VALUE'):
                fail('UNSUPPORTED_CLAIM', '所选表格位置缺少可交付的计算结果。', path, valueState=state)
            if 'format' in binding:
                validate_number_format(binding['format'])
            raw = row['values'][name]
            payload[key] = {'value': raw, 'display': '' if raw is None else number_text(raw, binding.get('format'), grouping=True),
                            'unit': column.get('unit') or '', 'valueState': state, 'valueRef': ref,
                            'rowRef': row['rowRef'], 'field': name, 'measure': column['label'], 'objectLabel': '',
                            'basis': {'kind': 'CALCULATED', 'operator': item['operator'], 'rowRef': row['rowRef'], 'column': name}}
            refs.add(ref)
            continue
        if not executable_field(item, binding.get('field'), binding.get('nodeRef')):
            fail('UNSUPPORTED_CLAIM', '所选字段尚无可用数值；请核对本层与逐层计算口径。', path,
                 **value_reference_details(item, binding.get('field'), binding.get('nodeRef')))
        try:
            if 'format' in binding: validate_number_format(binding['format'])
            raw = selected_value(item, binding.get('field'), binding.get('nodeRef'))
            # 来源空值仍按空展示；计算字段缺值不能悄悄变成“相差 元”。
            if raw is None and 'derivedId' in item:
                fail('INVALID_VALUE_REF', '所选计算字段没有可展示的标量数值。', path,
                     **value_reference_details(item, binding.get('field'), binding.get('nodeRef')))
            formatted = '' if raw is None else (raw if binding.get('field') == 'unit' else number_text(raw, binding.get('format'), grouping=True))
        except AnalysisError as exc:
            raise AnalysisError(exc.code, str(exc), {**(exc.details or {}), 'path': path}) from exc
        subject = item
        if 'formulaTrace' in item:
            target = binding.get('nodeRef') or item['formulaTrace']['targetFactRef']
            subject = known[target]
        payload[key] = {'value': raw, 'display': formatted, 'unit': item.get('unit') or '',
                        'objectLabel': subject.get('objectLabel', ''), 'measure': ' / '.join(subject.get('headers', [])),
                        'valueState': item.get('valueState'), 'valueRef': ref,
                        'field': binding.get('field', 'value'), 'nodeRef': binding.get('nodeRef'),
                        'context': fact_context(subject) if 'factId' in subject else None,
                        'basis': {'kind': 'SOURCE' if 'factId' in item else 'CALCULATED',
                                  'operator': item.get('operator'), 'field': binding.get('field', 'value'),
                                  'targetFactRef': subject.get('factId')}}
        if item.get('operator') == 'DESCRIBE':
            field = binding.get('field', 'value')
            payload[key]['unit'] = '项' if field in item['counts'] else '%' if field == 'topShare' else item.get('unit') or ''
            payload[key]['valueState'] = 'PRESENT' if raw is not None else 'NO_VALUE'
        refs.add(ref)
    used = set(SLOT.findall(source))
    partial = artifact.get('partialReason')
    unknown = used - set(payload) - ({PARTIAL_SLOT} if partial else set())
    if unknown:
        source_path = '/document/markdown' if 'markdown' in document else '/document/html'
        fail('INVALID_DOCUMENT_BINDING', '正文中的数值占位符缺少来源。请在 document.bindings 中绑定当前分析的事实或计算结果。',
             source_path, unknownKeys=sorted(unknown), bindingPath='/document/bindings',
             bindingOperation='replace' if 'bindings' in document else 'add')
    checked = DocumentCheck(source)
    checked.feed(source)
    checked.close()
    _check_magnitude_bindings(source, payload, '/document/markdown' if 'markdown' in document else '/document/html')
    if checked.counts != {'html': 1, 'head': 1, 'body': 1} or checked.head_end is None:
        fail('INVALID_DOCUMENT_HTML', '提交完整 HTML 文档，包含唯一的 html、head、body。', '/document/html')
    inserts = []
    if 'html' in document and history_blocks:
        from .report_markdown import parser
        position = next((p for p in (checked.first_trend_start, checked.main_end, checked.body_end) if p is not None), None)
        if position is not None:
            inserts.append((position, parser().render('\n\n'.join(history_blocks))))
    if 'html' in document and notes:
        position = checked.summary_end or checked.main_end or checked.body_end
        if position is None:
            fail('INVALID_DOCUMENT_HTML', '分月编制报告需要闭合正文以展示建议数的依据。', '/document/html')
        paragraphs = ''.join('<p>' + escape(note).replace('{', '&#123;') + '</p>' for note in notes)
        inserts.append((position, paragraphs))
    if partial and PARTIAL_SLOT not in checked.text_slots:
        fail('PARTIAL_RESULT_UNDISCLOSED', '部分交付须在可见正文放置 {{analysisPartialReason}}，位置与样式由模型决定。', '/document/html')
    from .period_trends import covering_period_comparison, selected_trends, trend_catalog
    catalog = trend_catalog(artifact)
    if 'html' in document and (pair := covering_period_comparison(catalog)) and pair not in checked.trend_refs:
        # Keep authored figures bound to their original refs. Supply the shared-axis comparison once.
        position = checked.first_trend_start if checked.first_trend_start is not None else checked.body_end
        if position is not None:
            inserts.append((position, f'<div data-analysis-trend="{escape(pair)}"></div>'))
            checked.trend_refs.append(pair)
    for position, markup in sorted(inserts, key=lambda item: item[0], reverse=True):
        source = source[:position] + markup + source[position:]
    trends = selected_trends(catalog, checked.trend_refs)
    if 'markdown' in document:
        refs.update(fact['factId'] for fact in artifact['facts'])
    if not bindings and not datasets and not trends and not refs:
        fail('INVALID_DOCUMENT', '请绑定真实数值、结果集合或时期折线图。')
    for chart in trends.values():
        if chart.get('derivedRef'):
            refs.add(chart['derivedRef'])
        else:
            refs.update(point['ref'] for line in chart['series'] for point in line['points'] if point)
    updates = {item['taskId']: item['refs'] for item in artifact.get('workRefs', [])}
    for task in artifact.get('plan', {}).get('workPlan', []):
        if task['kind'] != 'COMPUTATION': continue
        for reference in updates.get(task['taskId'], task['refs']):
            from .scalar_references import reference_id
            ref = reference_id(reference)
            value = known.get(ref, {})
            if (value.get('operator') in ('SORT', 'RANK') and value.get('calculationValidation') == 'PASS'
                    and ref not in dataset_refs):
                fail('ORDER_DATASET_REQUIRED', '已声明的排序须绑定 document.datasets 并遍历 rows，不能仅绑定金额后手排。',
                     '/document/datasets', valueRef=ref, taskId=task['taskId'])
    frame_data = {'values': payload, 'sets': datasets, 'staticKeys': sorted(checked.text_slots & set(payload))}
    if history_grids:
        frame_data['allocationQuotaRefs'] = sorted({ref for grid in history_grids for ref in grid['quotaRefs']})
    frame_data['trends'] = trends or {}
    data_json = json.dumps(frame_data, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c').replace('\u2028', '\\u2028').replace('\u2029', '\\u2029')
    frame_key = digest({'rendererVersion': 'static-bindings-3', 'source': source,
                        'data': payload, 'sets': datasets, 'trends': trends, 'partialReason': partial,
                        **({'allocationQuotaRefs': frame_data['allocationQuotaRefs']} if history_grids else {})})
    runtime = Path(__file__).with_name('document_runtime.js').read_text('utf-8').replace('FRAME_KEY', json.dumps(frame_key))
    formula_trends = [node['periodTrend']['trendRef'] for dataset in datasets.values() if dataset.get('kind') == 'FORMULA'
                      for node in dataset.get('nodes', []) if node.get('periodTrend')]
    trend_refs = list(dict.fromkeys([*trends, *formula_trends]))
    trend_runtime = Path(__file__).with_name('document_trend.js').read_text('utf-8') if trend_refs else ''
    if any(chart.get('periodComparison') for chart in trends.values()):
        trend_runtime += '\n' + Path(__file__).with_name('document_period_comparison.js').read_text('utf-8')
    runtime = runtime.replace('/* TREND_COMPONENT */', trend_runtime)
    if 'data-analysis-waterfalls' in source:
        component = Path(__file__).with_name('document_waterfalls.js').read_text('utf-8')
        runtime = runtime.replace('/* TREND_COMPONENT_END */', component)
    if 'markdown' in document and 'data-markdown-comparison=' in source:
        component = Path(__file__).with_name('document_comparison.js').read_text('utf-8')
        runtime += '\n' + component
    injection = (f'<meta http-equiv="Content-Security-Policy" content="{escape(CSP, quote=True)}">'
                 f'<script id="analysis-host-data" type="application/json">{data_json}</script>'
                 f'<script id="analysis-host-runtime">{runtime}</script>')
    # Never substitute inside the injected source labels or numeric payload.
    def substitute(match):
        key = match[1]
        if key == PARTIAL_SLOT:
            return escape(str(partial))
        # Comments preserve element structure, CSS selectors and textContent.
        # A text range identifies this occurrence even when another value equals it.
        marker = f'analysis-static:{frame_key}:{key}'
        return f'<!--{marker}:start-->{escape(str(payload[key]["display"]))}<!--{marker}:end-->'
    replace = lambda part: SLOT.sub(substitute, part)
    compiled = replace(source[:checked.head_end]) + injection + replace(source[checked.head_end:])
    if len(compiled.encode('utf-8')) > MAX_DOCUMENT_BYTES:
        fail('DOCUMENT_TOO_LARGE', '绑定后的页面超过展示容量，请缩小展示范围。')
    from .allocation_display import require_proposal_source, shows_monthly_proposal, verify_report_tables
    if turn:
        from .budget_variance import attainment_basis, check_attainment_conclusion
        from .turn_completion import _VisibleText
        question = turn.state.get('request') or ''
        basis = attainment_basis(artifact, question)
        if basis:
            visible = _VisibleText()
            visible.feed(source)
            check_attainment_conclusion(basis, question, document.get('markdown') or ''.join(visible.parts))
    if turn and (window := turn.state.get('allocationHistory')) and shows_monthly_proposal(artifact, compiled):
        require_proposal_source(service, review_view, window, '/document')
    forecast = turn.state.get('forecastFollowup') if turn else None
    verify_report_tables(review_view, compiled, forecast=forecast)
    excerpt = ''
    if forecast:
        from .allocation_display import _ReportTables, forecast_excerpt
        visible = _ReportTables(visible_only=True)
        visible.feed(compiled)
        visible.close()
        excerpt = forecast_excerpt(forecast, visible.tables, document.get('markdown', ''))
    elif turn and turn.state.get('closingForecast') and not artifact.get('partialReason'):
        from .forecast_delivery import brief
        excerpt = brief(turn.state['closingForecast'])
    return {'version': DOCUMENT_VERSION, 'title': title.strip(), 'html': compiled,
            **({'forecastExcerpt':excerpt} if excerpt else {}),
            **({'allocationBaselines': baselines} if baselines else {}),
            **({'allocationOutputRefs': selected} if selected and 'markdown' in document else {}),
            **({'markdown': document['markdown'], 'figureSources': figures, 'sourceTableCounts': appendix_counts} if 'markdown' in document else {}),
            'contentDigest': digest(compiled), 'frameKey': frame_key,
            'bindings': deepcopy(bindings), 'valueRefs': sorted(refs | dataset_refs),
            'datasets': datasets, 'datasetBindings': deepcopy(document.get('datasets', [])),
            **({'periodTrendRefs': trend_refs} if trend_refs else {}),
            'staticBindingKeys': sorted(checked.text_slots), 'hasScripts': bool(checked.scripts),
            'numericBindingKeys': sorted(key for key, value in payload.items() if value['value'] is not None and value['field'] != 'unit'),
            'bindingCount': len(bindings), 'datasetCount': len(datasets)}


def diagnostics(document):
    return {'visualInspectionPerformed': False, 'warnings': [], 'document': {
        'version': DOCUMENT_VERSION, 'bindingCount': document['bindingCount'], 'datasetCount': document['datasetCount'],
        'contentDigest': document['contentDigest'], 'sourceValuesValidated': True,
        'freeTextSemanticsValidated': False, 'scriptOutputValidated': False,
        'note': '已校验引用与计算条件；实际图形、自由文字及交互需查看预览。'}}


def static_fact_refs(artifact):
    doc = artifact.get('freeDocument', {})
    keys = set(doc.get('staticBindingKeys', []))
    known = {v['derivedId']: v for v in artifact['derivedValues']}
    facts = {f['factId'] for f in artifact['facts']}
    result = set()
    for binding in doc.get('bindings', []):
        if binding['key'] not in keys: continue
        ref, field = binding['valueRef'], binding.get('field', 'value')
        if ref in facts and field == 'value': result.add(ref)
        if field == 'sourceValue' and ref in known:
            value = known[ref]
            if 'formulaTrace' in value: result.add(binding.get('nodeRef') or value['formulaTrace']['targetFactRef'])
            elif 'reconciliation' in value: result.add(value['inputRefs'][0])
    return result


def standalone_html(document):
    """The downloaded artifact retains the same isolated content as the inline card."""
    html = escape(document['html'], quote=True)
    title = escape(document['title'])
    return (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>'
            '<style>html,body{margin:0;width:100%;height:100%}iframe{border:0;width:100%;height:100%;display:block}</style>'
            '</head><body>'
            f'<iframe data-analysis-document="free-html-1" title="{title}" sandbox="allow-scripts" referrerpolicy="no-referrer" srcdoc="{html}"></iframe>'
            '</body></html>')

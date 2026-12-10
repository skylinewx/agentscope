"""Readable task decisions; host-owned historical proof stays in persisted state."""
from .allocation_evidence import plan_for_reference
from .business_tables import encode


def render(value):
    def cell(item):
        if isinstance(item, (dict, list)):
            item = encode(item)
        return str(item if item is not None else '').replace('|', '\\|').replace('\n', ' ')

    sections = [f"本轮任务：{value.get('mode', '')}；{value.get('goal', '')}", value.get('intentSummary', '')]
    if value.get('forecastBrief'):
        sections.append(value['forecastBrief'])
    if components := value.get('referencedComponents'):
        if 'items' in components:
            title = ' / '.join(str(v).strip() for v in [components.get('form'), *(components.get('headers') or [])] if v)
            lines = [title + '的直接构成（上轮已查）：', '| 分项 | 来源值 | 单位 |', '|---|---:|---|']
            lines.extend(f"| {cell(r['name'])} | {cell(r['value']) if r['state']=='PRESENT' else cell(r['state'])} | {cell(r['unit'])} |"
                         for r in components['items'])
            sections.append('\n'.join(lines))
        else:
            sections.append(f"上轮有 {components['count']} 个直接分项。AnalysisInspect 使用 analysisRef={components['analysisRef']}，section=derived。")
    if basis := value.get('allocationBasis'):
        sections.append(('分月依据取自 ' + cell(basis['historyPeriod']) + '。' if basis['historyPeriod'] else '按已登记的业务安排编制。') + basis['verification'])
        if basis.get('referencePeriods'):
            sections.append('选用的来源期间和情景：' + cell(basis['referencePeriods']))
        if not value.get('allocationInputs'):
            sections.append('用 AnalysisPython 的 monthlyPlan 编制月表。按本轮选定的科目取年度额度。需要历史数据时，再取各参考期间和情景的金额。'
                            '用户要求各分项分别编制时，通过 DATA_COMPOSITION 取年度额度的直接分项，再用 AnalysisBuild 采用回执。'
                            '年度单元格取全年，逐月分组用于历史输入和最终月表。')
        if basis.get('plans'):
            sections.append('按声明的方案编制；monthlyPlan 或 allocation 的 planId 对应该版标识。' + cell(basis['plans']))
        if comparison := basis.get('historicalComparison'):
            sections.append('上次指定的历史版依据为 ' + cell(comparison['historyPeriod']) + '。' + comparison['next']
                            + ' 重建对照版时用 monthlyPlan.referenceBasis=PREVIOUS，原版也可用 monthlyPlan.historyPeriod 指明已登记的期间。本轮沿用自己的参考期间和情景。')
        if basis.get('next'):
            sections.append(basis['next'])
        if basis.get('annualParentQuery'):
            sections.append('先取合计科目的年度预算，目标用 DATA_COMPOSITION。按该年度单元格的直接分项取指定情景的历史金额并编制月表。'
                            '年度取数使用下列参数，保留年度时期和空分组。多张表同时命中时，按已确认的表样选择，并保留各表的空值状态。\n' + cell(basis['annualParentQuery']))
        if basis.get('memberQueries'):
            sections.append('已按原问的年度额度和历史期间准备 execute_budget_query 取数条件。'
                            '年度额度和所选情景的历史金额分别取数，每个取数对象使用独立 target。'
                            '确认原问指定的单位已填入各次请求的组织机构 dimensionScopes，然后执行。'
                            '原问同时点出合计科目时，把它作为单独 target 一并取回核对。分摊只采用点名分项。\n'
                            + '\n'.join(cell(request) for request in basis['memberQueries']))
        for plan in basis.get('deliveredHistoricalPlans', []):
            sections.append('已交付月表 ' + cell(plan['baseline']) + '。比较时引用这版实际交付的逐月金额。'
                            + (cell(plan['previousAmounts']) if plan.get('previousAmounts') else '可用 AnalysisInspect 读取该月表。'))
            if plan.get('guidedPlan'):
                if plan.get('historyPeriod') == basis['historyPeriod']:
                    sections.append('沿用这版额度和历史时，可在 AnalysisTask.declare 用 analysisRef='
                                    + cell(plan['baseline']['analysisRef']) + ' 载入原报告的完整输入，再据此编制第二版。')
                sections.append('同一额度沿用这些已核验的取数坐标。准备本轮输入后，AnalysisPython 的 monthlyPlan 使用 '
                                + cell(plan_for_reference(plan['guidedPlan'], basis['historyPeriod'], structured='referencePeriods' in basis)) +
                                '。rules 只列有专门安排的分项，其余按本轮所选来源计算。窗口外月份按已确认的月均安排时设 missingMonthWeight=OBSERVED_MEAN。')
        if data := value.get('allocationInputs'):
            sections.append(f"年度额度 {data['annualCount']} 项，本轮 {data['historyPeriod']} 历史来源 {data['actualCount']} 格，"
                            + ('已冻结，可直接将 inputSetRef=' + data['inputSetRef'] + ' 交给 AnalysisPython.monthlyPlan。'
                               if data.get('inputSetRef') else '已取得。用 AnalysisTask.declare 采用如下 subjectSources 后，使用返回的冻结输入。' + cell(data['subjectSources'])))
            if data.get('monthlyPlan') and data.get('inputSetRef'):
                sections.append('可直接用于 AnalysisPython 的 monthlyPlan ' + cell(data['monthlyPlan']))
        if issue := value.get('allocationSourceIssue'):
            sections.append('分月输入准备结果 ' + cell(issue))
    if value.get('comparisonStatus'):
        sections.append(value['comparisonStatus'])
        if value.get('mode') == 'DIRECT':
            return '\n\n'.join(section for section in sections if section)
    for trace in value.get('executionTraces', []):
        from .history_references import trace_markdown
        sections.append(trace_markdown(trace))
    members = [item for item in value.get('historyReferences', []) if item['use'] == 'MEMBERS']
    if members:
        sections.append('按已选成员重新取数：' + '、'.join(cell(item['sourceRef']) for item in members) +
                        '。提交本轮指标和时期；成员绑定由宿主传入。')
    for item in value.get('historyReferences', []):
        if item['use'] in ('TASK', 'FORM'):
            sections.append(('采用原表样' if item['use'] == 'FORM' else '采用原任务') + ' ' + cell(item['name']))
    intent = value.get('intent', {})
    if intent:
        sections.append('\n'.join(['| 有效条件 | 内容 |', '|---|---|',
            *(f'| {cell(key)} | {cell(item)} |' for key, item in intent.items())]))
    sources = value.get('subjectSources', [])
    if value.get('sourceQueryRequired'):
        sections.append(value['sourceQueryRequired']['next'])
    if value.get('reusedAnalysis'):
        report = value['reusedAnalysis']
        sections.append(f"已复用报告 {report['analysisRef']} 和原计算。原审核状态 {report.get('reviewStatus') or '未登记'}。"
                        '要求审核、继续审核并展示结论，用 AnalysisPublish 的 REVIEW。宿主复用已审计算，按状态续审或复核正文。仅查阅历史意见用 VIEW。'
                        '实质问题按定位修订；仅有建议时展示原结论及建议即可。需要查看冻结明细仍可使用 AnalysisInspect。')
    elif sources:
        sections.append('\n'.join(['| 用途 | 来源 | 运算输入组 | 行数 | 内容 |', '|---|---|---|---:|---|',
            *(f"| {cell(item['role'])} | {cell(item['sourceRef'])} | {cell(item['inputRef'])} | {cell(item.get('rowCount'))} | {cell(item.get('label'))} |"
              for item in sources)]))
        sections.append('以上输入组已采用。统计整组用 inputRef，细分列用来源 columnName。')
    elif value.get('mode') in ('ANALYSIS', 'REPORT'):
        sections.append('尚未明确采用来源组。需要选择多个候选或子集时，先读 sources，再以 subjectSources 完整声明采用集合。')

    prepared = value.get('preparedFormulaInputs')
    if prepared is not None:
        targets = prepared.get('targets', [])
        ready = prepared.get('ready', sum('captureRef' in target and 'error' not in target for target in targets))
        sections.append(f"公式材料：预期 {prepared['expected']} 个目标，就绪 {ready} 个。")
        sections.append('\n'.join(['| 目标 | 输入组 | 状态 | 材料或缺口 |', '|---|---|---|---|',
            *(f"| {cell(item.get('subject'))} | {cell(item.get('inputRef'))} | {'待补' if 'error' in item else '已准备'} | {cell(item.get('error', item.get('captureRef')))} |"
              for item in targets)]))
        if prepared.get('boundaries'):
            sections.append('来源边界：' + cell(prepared['boundaries']))
        if value.get('pendingMembers'):
            sections.append('尚待确认的成员来源：' + cell(value['pendingMembers']))
        elif value.get('preparedAnalysis'):
            base = value['preparedAnalysis']
            sections.append('已复算并保存构成。' + cell({k: base[k] for k in ('analysisRef', 'inputSetRef', 'documentDraft') if k in base}))
            if plans := base.get('monthlyPlanOptions'):
                sections.append('若本轮要求按分项编制，下面列出了表内直接分项及其年度额度所用的计算入口。'
                                '选择相符的 calculation 交给 AnalysisPython；历史待取时按返回的 subjectSources 采用。'
                                + cell(plans))
            sections.extend(str(s) for s in base.get('material', []))
            sections.append('可用图表：' + cell(base.get('markdownFigures', [])))
        elif ready == prepared['expected'] and prepared['expected'] > 0:
            sections.append('公式目标及依赖已取得，标准复算使用已选主体的 FORMULA_CHECK。')
            if value.get('delivery') == 'DOCUMENT':
                sections.append('每个主体默认展开最能解释结果的构成层，其余已返回的计算层可折叠查看。')
        else:
            sections.append(prepared.get('next', '按实际缺口处理，保留已完成目标。'))
    else:
        sections.append(value.get('next', ''))
    if value.get('delivery') == 'DOCUMENT' and not value.get('reusedAnalysis') and not value.get('pendingMembers'):
        sections.append('构建后可直接提交 Markdown 正文或写入 documentDraft.path，从 markdownFigures 复制所需图表引用。')
    if value.get('mode') == 'DIRECT':
        if replay := value.get('requeriedTable'):
            if replay.get('captureRefs') and not replay.get('error'):
                sections.append('已按原查询条件重新读取业务表。用本次回执中返回的全部指标交付结果。'
                                '需要查看明细时，QueryResultRead 使用 ' + cell(replay['captureRefs']))
            else:
                sections.append('按原条件取数尚未成功。请依据本次回执恢复原查询。' + cell(replay.get('error')))
        sections.append('仅查询/排序时取得结果即可答复；用户未要求的合计、占比及报告无需作为交付前置步骤。'
                        '继续同一指标仅改范围/排序时，查询可省略未变化的 targets，由宿主恢复已确认条件。')

    objectives = value.get('objectives', [])
    if objectives:
        for item in objectives:
            if item.get('membersFromObjective'):
                sections.append(f"目标 {item['objectiveRef']} 使用取值目标 {item['membersFromObjective']} 的实际成员。")
        bound = any(i.get('sourceRef') for i in objectives)
        table = ['| 目标引用 | 用途 | 业务能力 | 需要回答的问题 |' + (' 已绑定来源 |' if bound else ''),
                 '|---|---|---|---|' + ('---|' if bound else '')]
        for item in objectives:
            capability = '数据构成' if item['capability'] == 'DATA_COMPOSITION' else '取值'
            row = f"| {cell(item['objectiveRef'])} | {cell(item['role'])} | {capability} | {cell(item.get('question'))} |"
            table.append(row + (f" {cell(item.get('sourceRef'))} |" if bound else ''))
        sections.append('\n'.join(table))
        if len(objectives) > 1 and all(i['capability'] == 'DATA_COMPOSITION' and i['role'] == 'PRIMARY'
                and not (i.get('sourceRef') or i.get('membersFromObjective')) for i in objectives):
            sections.append('各科目共用查询条件时，同一次 execute_budget_query 的 targets 列齐上表的科目，'
                            '分别保留各自的限定条件；用户指定的统计与展示要求填 presentation。')
        if (value.get('mode') in ('ANALYSIS', 'REPORT') and not value.get('reusedAnalysis')
                and {i['capability'] for i in objectives if i['role'] == 'PRIMARY'} == {'VALUES'}):
            sections.append('当前主体只取值。要解释具体数值如何形成，选定对象后为主体追加 DATA_COMPOSITION；只做口径比较时可直接使用已取值。')
    policy = {key: flag for key, flag in value.get('executionPolicy', {}).items() if flag is False}
    if policy:
        sections.append('本轮执行限制 ' + cell(policy))
    directory = value.get('availableContexts', {})
    contexts = directory.get('contexts', [])
    if contexts:
        sections.append('\n'.join(['| 上下文 | 用户原问 | 条件 |', '|---|---|---|',
            *(f"| {cell(i['contextRef'])} | {cell(i.get('request'))} | {cell(i.get('intent'))} |" for i in contexts)]))
        if directory.get('nextOffset') is not None:
            sections.append(f"更多上下文使用 contexts，nextOffset={directory['nextOffset']}。")
    context = value.get('followupScope', {}).get('context', {})
    latest = value.get('followupScope', {}).get('latestSourceScope')
    if latest:
        sections.append('本次选择与最近交付的范围不同。上轮用户原问：' + cell(latest['request'])
                        + '；已生效范围：' + cell(latest['conditions'])
                        + '。未指定新机构时沿用此范围，可用 context.contextRefs 选择 ' + cell(latest['contextRef'])
                        + '；本轮明确的机构或层级优先。')
    if context.get('contextRefs'):
        sections.append('采用的上下文 ' + cell(context['contextRefs']))
    if value.get('selectedGroupingCaptureRefs'):
        sections.append(cell(value['selectedGroupingCaptureRefs']))
    return '\n\n'.join(section for section in sections if section)

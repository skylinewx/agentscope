"""Single public task contract for the coordinated result-reference upgrade."""

DIRECT_QUERY_DECLARATION = ('只需并列取值时用 DIRECT + comparison。要先根据差异或排序选出对象、再解释其构成时用 ANALYSIS；comparison 可用于其中的取值。'
                            '追问“那个月的费用明细”等先用 sources 确认原指标和表，选定时期后，在原预算和实际各自的 DATA_COMPOSITION 目标填 sourceRef 和 dataPeriod，宿主只展开匹配的单元格。'
                            '同一张表里的不同指标也各占一项。shared 填共同原词，每项 terms 填自己的词，宿主直接取数。单项或联合筛选用 queryTargets 登记目标 id。'
                            '另需计算、换算或解释查询过程时省略 queryTargets。完成查询后宿主附来源表，正文直接解读；额外要求仍须完成。')

DESCRIPTION = (
    f'每个用户轮先 declare。编制月度建议时，用 allocationIntent.referencePeriods 逐段声明参考时期及情景。{DIRECT_QUERY_DECLARATION}宿主展示查询条件和结果表，有值时附一两句业务解读，整次无数据或全为空值时直接交表。ANALYSIS 用于分析，REPORT 用于明确报告。'
    '按用户要看的内容选择 VALUES 或 DATA_COMPOSITION。任意单位、时期、情景及其组合可比较。需要不同情景和时期作运算输入时，用 comparison.items 分别登记每一项的指标、情景和时期。金额、差额、趋势和按表内维度看分布用 VALUES。追溯一个数由哪些业务分项形成时，用 DATA_COMPOSITION。'
    '复合问题可先取值判断，再为相关对象追加目标。可选调查按需开展。'
    'goal 默认用本轮原问。沿用上一批成员查新值时只声明本轮目标；用户要求续做时再接续未完成的任务。'
    'intent 和 scopeEdits 只填变化项，null 明确解除。'
    '只填本轮变化。比较已取得的值用 FACTS 引用相应结果，直接分析其原范围；解释某一期时仅补该期构成。明确扩大对象时提交新范围。'
    'allocationIntent 按用户意图区分参考资料、强制占比和方案数。同一份方案可参考多个年度。历史全零或为空时改用 AI 建议，是同一版的备选依据。'
    'contexts/sources 查看可选来源。subjectSources 完整替换采用集合，分主体和对照；目标可只追加自己的来源。'
    '建立或续用报告后直接发布。action=tools 查看工具，按需填 toolName。'
    '数值筛选用查询 valueFilter，FACTS 沿用旧事实，MEMBERS 沿用成员取新值。'
    '仅审核旧报告时提供 analysisRef 和 executionPolicy。status 查看详情，blocked 引用实际失败。'
)


def schema(obj, array, text, string_map, intent_fields):
    nullable_text = {**text, 'type': ['string', 'null'], 'description': '省略保留本轮决定；非空业务原文设置；null 明确清除。'}
    intents = {field: dict(nullable_text) for field in intent_fields}
    intents['formExecutionYear'] = {**nullable_text, 'pattern': '^[1-9][0-9]{3}$',
        'description': '用户明确限定从哪一年度的表内取数时，填写数据加载时期的四位年份。所查数据的时期填 period。传 null 可清除限定。'}
    intents['task']['description'] = '用户指定的预算编制任务名称；场景放 scenario，报表名称放 form。null 清除。'
    intents['form']['description'] = '用户指定的业务报表名称；未指定表样时按指标查找。任务与表样的类型可由原词的本体候选确认。'
    intents['order']['description'] = '用户要求排序时填排序依据和方向。联合筛选默认按同一对象并排展示各指标。'
    member_selector = obj({'type': {'enum': ['VALUES', 'ALL', 'HIERARCHY', 'FILTER']},
                          'members': array(text, 1000, 1), 'rootText': {**text, 'description':
                              '点名机构用原名。ALL 含本级和全部下属，HIERARCHY 仅填根时取全部下属。'},
                          'level': {'type': 'integer', 'minimum': 1, 'maximum': 64},
                          'where': {'type': 'object'}}, ['type'])
    source_choice = obj({'sourceRef': text, 'role': {'enum': ['PRIMARY', 'REFERENCE', 'STRUCTURE']},
                         'membersFrom': text}, ['sourceRef'])
    result = obj({'action': {'enum': ['declare', 'status', 'blocked', 'select_results', 'contexts', 'sources', 'tools']},
        'mode': {'enum': ['DIRECT', 'ANALYSIS', 'REPORT']}, 'goal': text,
        'intent': obj(intents),
        'references': array(obj({'use': {'enum': ['FACTS', 'MEMBERS', 'FORM', 'TASK', 'QUERY_TRACE', 'REPORT', 'REQUERY']},
            'mention': text, 'role': {'enum': ['PRIMARY', 'REFERENCE', 'STRUCTURE']},
            'contextRef': text, 'sourceRef': text,
            'sourceCode': {**text, 'description': '引用原表样或原任务且仍有多个候选时，选用返回的编码。'}}, ['use', 'mention']), 20, 1),
        'context': obj({'mode': {'enum': ['CONTINUE', 'NEW', 'SYNTHESIZE'],
                                 'description': '普通取数直接填写本轮目标，系统处理可沿用的条件和表样。明确选择先前结果或综合多个来源时再指定上下文。'},
                        'contextRefs': {**array(text, 20), 'uniqueItems': True}}, ['mode']),
        'contextRefs': {**array(text, 20), 'description': '仅 action=sources：目录需要检索的历史上下文；declare 选择上下文使用 context.contextRefs。省略读取当前相关来源。'},
        'subjectSources': array(source_choice, 100, 1),
        'scopeEdits': array(obj({'dimensionHint': {**text, 'description': '元数据中的维度名称；层级数值填 selector.level。若此前登记了错误维度名，在同一声明中对原名称填 selector=null，并按正确维度名保留原选择条件。'}, 'selector': {'anyOf': [member_selector, {'type': 'null'}]}},
                               ['dimensionHint', 'selector']), 32),
        'materials': array(obj({'role': {'enum': ['PRIMARY', 'REFERENCE', 'STRUCTURE']},
            'kinds': {**array({'enum': ['VALUES', 'FORMULAS']}, 2, 1), 'uniqueItems': True}}, ['role', 'kinds']), 3, 1),
        'investigations': array(obj({key: text for key in ('requirement', 'userQuote', 'scope')},
                                   ['requirement', 'userQuote', 'scope']), 20),
        'executionPolicy': {**obj({'sourceQueries': {'type': 'boolean'}, 'computations': {'type': 'boolean'},
                                  'userQuote': {**text, 'description':'本轮限制操作的原文；中途新增限制时必填。'}}, []),
                            'description': '用户明确禁止重新取数或计算时才设为 false。调整查询条件或优先使用已有材料时省略。'},
        'formulaSubjects': {**array({'oneOf': [string_map, text,
            obj({'sourceRef': text, 'inputRef': text, 'factRefs': array(text, 1000, 1)}, ['sourceRef', 'factRefs'])]}, 100, 1),
            'description': '优先使用 {sourceRef,factRefs:[来源实际返回的 factId/memberRef]}。展示名称不是引用；维值映射只接受来源编码。多个来源分别指定，不能默认最近一个。'},
        'groupingCaptureRefs': {**array(text, 20), 'uniqueItems': True},
        'delivery': {'enum': ['TEXT', 'DOCUMENT']},
        'resultRefs': array(obj({'pythonRunRef': text, 'outputRefs': array(text, 1000, 1)},
                                 ['pythonRunRef', 'outputRefs']), 50, 1),
        'search': {'type': 'string', 'maxLength': 200}, 'offset': {'type': 'integer', 'minimum': 0},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 20},
        'reason': text, 'failedToolCallIds': array(text, 20, 1), 'evidenceCaptureRefs': array(text, 20, 1)}, ['action'])
    result['properties']['historyPeriod'] = {'oneOf': [text, array(text, 100, 1)],
        'description': '兼容此前按原文登记的历史期间。新编制可用 allocationIntent.referencePeriods 逐段给出时期及情景。'}
    result['properties']['allocationIntent'] = {**obj({
        'plans': array(obj({'id': text, 'method': {'enum': ['GUIDED', 'HISTORY_SHARE']},
            'userQuote': text, 'nonnegativeMonths': {'type': 'boolean', 'description': '仅此版需要每月金额非负时填 true。'}, 'equalMonths': {'type':'boolean', 'description':'该版所有分项均要求按月等额时填 true。'}}, ['id', 'method']), 20, 1),
        'scope': {'enum':['FORM_COMPONENTS','SELECTED_MEMBERS'], 'description':'当前表内的单个总科目或多个科目均可选 FORM_COMPONENTS。沿用先前选中的对象或已发布月表时用 SELECTED_MEMBERS，并选择对应上下文。'},
        'members': {**array(text, 95, 1), 'description':'用户明确限定整张月表范围时列出各项。表内父项由 metric 指定，单独结算的项目填入各自的分摊规则。'}, 'componentQuotas': {'type': 'boolean',
            'description': '仅在用户要用各分项自己的年度额度分月时选 true。对一个科目分月时用该科目的年度额度与月度历史。'},
        'referencePeriods': {**array(obj({'periodRequest': {'type': 'object', 'description': '与取数相同的时期对象。PERIOD 用 start，RANGE 用 start 和 end，YEAR_TO_DATE 用 end。每个端点填 type（YEAR、HALF_YEAR、QUARTER、MONTH）、year 或 yearOffset，以及适用的期号 period。'},
            'scenario': text, 'periodText': text,
            'emptyForecastBasis': {**text, 'description':'仅在这段预计为空且允许使用全年预计余额时，引用用户授权此计算的原话。直接取得的月预计优先。'},
            'anchorYear': {'type':'integer', 'minimum':1000, 'maximum':9999,
                           'description':'相对年偏移所用的基年，取自已确认的业务日期或应用回执。也可直接提供已解析的绝对年。'}}, ['periodRequest', 'scenario']), 100),
            'description': '逐段登记参考期间和来源情景。年份或情景变化可分段，同一原话可供多段共用。确认无历史依据的业务安排填 []。'},
        'componentQuote': {**text, 'description': '可引用用户指定各分项额度的原话。表内构成和已选择的业务范围也可提供分项依据。'},
        'shareMembers': array(text, 95, 1), 'historyMembers': {**array(text, 95, 1), 'description':'有单独业务安排且还需参考历史的已点名分项。整版参考各项自己的历史时省略此字段，父科目放在 metric。'}, 'quotaYear': {'type': 'string', 'pattern': '^[0-9]{4}$'},
        'nonnegativeMonths': {'type': 'boolean', 'description': '用户或已确认编制规则明确要求每月建议金额非负时填 true。此约束只检查建议金额，历史退款保留符号。'},
        'annualScenario': {**text, 'description':'编制年度的额度情景，默认预算。参考年度的全年预计是历史输入，填在相应参考段。'},
        'annualSourceText': {**text, 'description':'额度选用其他情景且参考期也用该情景时，引用单独指定编制年度额度的原话。'},
        'historyDimensions': {**string_map,
            'description': '只列历史取数相对年度额度确实不同的版本等维度。各段情景填在 referencePeriods，并按回执核对。'},
        'compareQuotaChanges': {'type':'boolean', 'description':'比较同一业务项目调整额度前后的月表时填 true。'}}, ['plans']),
        'description': '按本轮业务要求声明交付的各版，可用 userQuote 保留原话。GUIDED 可采用多期历史、业务安排或混合方法；用户明确要求严格按占比时选 HISTORY_SHARE。单版内只有部分科目按占比时选 GUIDED 并用 shareMembers 指定。members 列用户点名的完整科目。严格按占比分月时，该科目的权重取自所选参考时期和情景的金额。要求分别分配各分项额度时才展开表内明细。annualScenario 和 historyDimensions 仅用于用户明确指定的不同情景或历史版本，填来源可验证的值。'}
    result['properties']['historyShareQuote'] = {**text, 'description': '保留用户提及历史分摊依据的原话。方案数和分项方法在 allocationIntent 登记，计算时使用相应 method。'}
    result['properties']['toolName'] = {**text, 'description': 'action=tools 选目录中的工具名。'}
    result['properties']['comparison'] = obj({
        'shared': array(text, 32),
        'priorScope': obj({'contextRef': text, 'sourceRefs': {**array(text, 100, 1), 'uniqueItems': True},
            'includePreviousValues': {'type': 'boolean'}}, ['contextRef']),
        'relationQuote': {**text, 'description':'用户要同时看多个口径或与先前结果比较时，引用表达这一关系的本轮原话。'},
        'calculationQuote': {**text, 'description': '除并列原值外还要求运算时，引用本轮要求小计、差额、比例等运算的原话。取值后使用同批回执完成计算。'},
        'items': array(obj({'terms': array(text, 32, 1), 'periodText': {**text, 'description': '用户原文时期，例如“去年同期”；解析的年份放 periodRequest。'},
                            'scenario': {**text, 'description': '该项的目标情景原词。'},
                            'scenarioQuote': {**text, 'description':'情景原词不同于应用成员名称时，引用本轮对应表达。'},
                            'form': text, 'task': text,
                            'dimensions': {'type': 'object', 'additionalProperties': array(text, 1000, 1),
                                           'description': '该项独有的维度名及成员原词列表。'},
                            'periodRequest': {'type': 'object', 'description': '单期例 {"kind":"PERIOD","start":{"type":"YEAR","yearOffset":-1}}。指定年份用 year。月号和季号用 period，如 {"type":"MONTH","year":2026,"period":2}。区间 RANGE 用 start/end，年初累计 YEAR_TO_DATE 用 end。periodText 单独保留原话。'},
                            'sameAs': {'type': 'integer', 'minimum': 1, 'description': '沿用前面已绑定来源的表、指标及本轮条件，只填写这一项变化的机构等维度、时期或情景。'},
                            'sourceRef': {**text, 'description': '从来源目录选择。单独填写沿用原值。附新机构等维度、时期或情景时，从同一表按新条件取数。'},
                            'contextRef': text, 'mention': {**text, 'description': '历史原值项填写本轮的指代原话。新查询项只需 terms。'}}), 100, 1),
        'groups': array({**array({'type': 'integer', 'minimum': 1}, 100, 2), 'uniqueItems': True}, 100, 1)
    }, ['items'])
    result['properties']['comparison']['properties']['calculation'] = {
        'enum': ['REMAINING_FORECAST'], 'description': '按全年预计和截至结账期的实际差额求剩余期间预计时选择，同时在 calculationQuote 引用本轮计算要求。'}
    result['properties']['comparison']['description'] = ('多项独立取值。只查数用 DIRECT；取数后还要分析、测算或编制方案时，在 ANALYSIS/REPORT 下把这些项作为材料，并保留最终目标。每项 terms 写完整指标或科目名称，可以相同。机构填 dimensions，时期填 periodText 和 periodRequest，情景填 scenario。shared 填其余共用条件。'
        '同一句比较不同时期或情景，每个指标在每种口径各列一项，填 terms、scenario、时期原话 periodText，以及解析出的 periodRequest。'
        '只切换到新的情景，用 intent.scenario 声明单项查询，沿用表和对象。旧情景仅作定位依据。需要旧值作对照时，在 comparison 引用表达比较关系的 relationQuote。'
        '逐项追问已交付的一组结果时，用 priorScope.contextRef 选那次交付。省略 sourceRefs 表示全部，选部分时列该次交付的来源引用，需要把原值也列来对照时可设 includePreviousValues。追问同一指标时每项可填同一 sourceRef，再填本项时期或 scenario；也可用本轮指代原词 mention 选来源。宿主沿用已确认的表、指标和对象。'
        '与前一次查得的金额作比较时，第一项用 mention 或 sourceRef 沿用原值，第二项用 sameAs:1 填变化的机构、时期或情景。两项都列出，某项为空时保留另一项的金额。'
        '宿主从原值确定表样、对象和参照期。sameAs 自动配对；其他配对用 groups 如 [[1,3],[2,4]]。'
        '业务词典命中一个完整科目时沿用原名。只有原问独立指定的对象或不同业务坐标才各列一项。一个指标按季度、月份列示用一次查询和 groupBy。'
        '单列金额可直接交付；需要累计或差额时保留计算目标并用工具计算。两门槛同时满足用查询筛选，数据构成或趋势分析用 objectives。')
    result['properties']['queryTargets'] = {**array(text, 100, 1), 'uniqueItems': True,
          'description': '单项查询、排序或多条件联合筛选时登记目标 id，例如 ["t1"]，取数 intentDraft.targets 复用这些 id。并列取值比较使用 comparison.items。还需要换算单位、选取限定名次或另行计算、分析时省略。'}
    result['properties']['objectives'] = array(obj({
        'capability': {'enum': ['VALUES', 'DATA_COMPOSITION']},
        'role': {'enum': ['PRIMARY', 'REFERENCE', 'STRUCTURE']},
        'question': {**text, 'maxLength': 500},
        'subjectText': {**text, 'description': '并列查构成时，填写原问中本项目的完整科目或指标名称，按业务表保留全名。'},
        'statisticsText': {**text, 'description': '用户明确要求的统计或展示方式可摘录于此，例如“合计和分项金额”。取数沿用这段原话。'},
        'objectiveRef': text, 'sourceRef': text,
        'independent': {'type': 'boolean', 'description': '已有目标采用同一来源、用途和能力，确需另立业务问题时使用。更新已有目标用 objectiveRef。'},
        'membersFromObjective': {'oneOf': [{'type': 'integer', 'minimum': 1}, text],
            'description': '用上一查询已选成员时直接填 sourceRef。本轮需要先筛选再分析时，在产生新成员的 VALUES 目标省略 sourceRef，在此填该目标序号或引用。父目标显式绑定 sourceRef 时，其成员已确定。'},
        'memberSourceRef': {**text, 'description': '仅当该取值目标返回多个候选范围时选择。'},
        'exploratory': {'type': 'boolean', 'description': '额外探索可标记 true；采用探索结论时仍需依据。'},
        'dataPeriod': {**text, 'description': '单一期取值可指定该目标的数据时期。按一期展开构成时选择 sourceRef，或用 membersFromObjective 选取成员，再在该来源中定位。'},
        'factRefs': {**array(text, 100, 1), 'uniqueItems': True},
    }, ['capability']), 20, 1)
    result['properties']['objectives']['description'] = (
        '按对象选取值或数据构成。简单查数可省略。多个目标用简短 question 区分。'
        '取得结果后可追加目标，或用返回的 objectiveRef 细化已有目标。'
        '分析一部分对象时先按条件取值，采用已筛结果，或同时选择来源和其中的实际行。'
        'sourceRef 指定整个来源，factRefs 指定其中的行。对照用 REFERENCE。')
    result['properties']['scopeEdits']['description'] = (
        '机构以本轮明确指向为准，未指定时沿用已选范围。单个机构与该机构的下属层级是两种范围。')
    result['properties']['references']['description'] = (
        '仅明确指向旧对象时填写。FACTS 用原值，MEMBERS 以原成员查新指标，QUERY_TRACE 解释原查询，'
        'REPORT 续审报告，REQUERY 按原条件重新查询。仅沿用原表样或原任务用 FORM / TASK。mention 用本轮原词。出现多候选后选实际引用。')
    result['allOf'] = [{'if': {'properties': {'action': {'const': 'declare'}}},
                        'then': {'required': ['mode']}},
                       {'if': {'required': ['contextRefs']},
                        'then': {'properties': {'action': {'const': 'sources'}}, 'required': ['action']}}]
    result['properties']['materials']['description'] = (
        '按完整问题分别选择主体与对照需要的证据，不由比较算子反推材料。'
        '解释主体结果形成用 PRIMARY VALUES+FORMULAS，对照仅比较用 REFERENCE VALUES；'
        '明确只比较规模或分布时两组 VALUES 即可，不自动展开对照全体公式。')
    return result

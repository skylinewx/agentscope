from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch


from analysis_extension.budget_period_selection import annual_caption_year
from analysis_extension.condition_context import allocation_period_batch, bind_allocation_scenario
from analysis_extension.conversation_context import immediate_result
from analysis_extension.objectives import coverage
from analysis_extension.models import AnalysisError
from analysis_extension.query_comparison import corrected_member_target, make_plan


class ForecastFollowupTests(TestCase):
    def test_monthly_comparison_accepts_the_business_names_in_the_verified_forecast(self):
        from analysis_extension.forecast_delivery import _followup_context
        previous = {'metric': '服务费用表-线路费', 'scenario': '预计及实际'}
        record = {'contextRef': 'prior', 'kind': 'DELIVERED', 'intent': previous}
        item = {'terms': ['线路费'], 'scenario': '预计数', 'periodRequest': {'kind': 'PERIOD',
                'start': {'type': 'MONTH', 'year': 2030, 'period': 12}}}
        state = {'request': '12月已填多少？没填的给建议数', 'mode': 'DIRECT',
                 'selectedContextRefs': ['prior'], 'businessContexts': [record],
                 'queryIntent': {'metric': '线路费', 'scenario': '预计数'},
                 'comparisonPlan': {'shared': ['单位甲', '服务费用表', '线路费'], 'items': [item]}}
        projection = {'scope': previous, 'sourceMetric': '线路费', 'formName': '服务费用表',
                      'organization': '单位甲', 'periods': ['2030Y0012']}
        self.assertIsNotNone(_followup_context(state, locating=True))
        self.assertIsNotNone(_followup_context(state, projection))
        for field, value in [('shared', ['单位乙']), ('items', [{**item, 'terms': ['租赁费']}]),
                             ('items', [{**item, 'scenario': '实际数'}])]:
            with self.subTest(field=field, value=value):
                trial = deepcopy(state)
                trial['comparisonPlan'][field] = value
                self.assertIsNone(_followup_context(trial, projection))

    def test_closing_value_goals_keep_the_forecast_and_actual_periods_independent(self):
        from analysis_extension.forecast_delivery import closing_value_plan, closing_source_facts

        intent = {'form': '管理费用', 'metric': '线路费', 'population': '东区'}
        for cutoff, target in [(9, '第四季度'), (11, '12 月')]:
            with self.subTest(cutoff=cutoff):
                request = f'东区《管理费用》线路费，2031 年全年预计完成多少？用 1—{cutoff} 月逐月实际算出 {target}预计。'
                actual = {'capability': 'VALUES', 'subjectText': '线路费', 'question': f'2031年1—{cutoff}月逐月实际线路费'}
                annual = {'capability': 'VALUES', 'subjectText': '线路费', 'question': '2031年全年预计线路费'}
                objectives = [actual, annual]
                plan, questions = closing_value_plan(request, intent, objectives)
                self.assertEqual(questions, [annual['question'], actual['question']])
                self.assertEqual([(i['scenario'], i['periodRequest']['kind']) for i in plan['items']],
                                 [('预计', 'PERIOD'), ('实际', 'RANGE')])
                self.assertEqual(plan['items'][1]['periodRequest']['end']['period'], cutoff)
                self.assertIsNotNone(closing_value_plan(request.replace('逐月实际', '的实际数'), intent, objectives))
                for other in [request.replace('算出', '无需计算'), request.replace('2031 年', '2030 年'),
                              request.replace('逐月实际', '逐月实际累计'), request.replace(target+'预计', '2月预计'),
                              request + '另列同口径预算。']:
                    self.assertIsNone(closing_value_plan(other, intent, objectives))
                self.assertIsNone(closing_value_plan(request, intent, [annual, {**actual, 'subjectText': '专线费'}]))
                self.assertIsNone(closing_value_plan(request, intent, [annual, {**actual, 'capability': 'DATA_COMPOSITION'}]))
                state = {'request': request, 'queryIntent': intent, 'objectives': objectives}
                contexts = [{'b': {'effectiveDimensions': {'MD_SCENE':'BUDGET'}}}]
                def row(period, scene=None, value=None):
                    return {'dimensions': {'DATATIME': period, **({'MD_SCENE':scene} if scene else {})},
                            'contextRef':'b', 'value':value}
                keep = [row('2031N0001', 'FORECAST', 300), row('2031Y0001', 'ACTUAL', 0),
                        row('2031Y0012', 'FORECAST')]
                other_rows = [row('2031Y0001', value=25), row('2031Y0001', 'FORECAST'),
                              row('2031Y0012', 'ACTUAL'), row('2030N0001','FORECAST')]
                self.assertEqual(closing_source_facts(state, keep+other_rows, contexts), keep)
                self.assertEqual(closing_source_facts({**state, 'request': '按月对比线路费的预算和实际'}, other_rows, contexts), other_rows)

    def test_two_spellings_of_a_confirmed_year_retain_the_annual_scope(self):
        from analysis_extension.scope_changes import intent_context, merge_intent, reconcile_period

        for proposed, inherited in [('2031年度', True), ('2030年', False),
                                    ('2031年1月', False), ('截至2031年11月', False)]:
            with self.subTest(proposed=proposed):
                state = {'previousQueryIntent': {'period': '31年'}, 'request': '这两项再比较一下'}
                intent = {'period': proposed}
                context = intent_context(state, {'mode': 'CONTINUE'}, intent)
                self.assertEqual('period' not in context['changedFields'], inherited)
                merge_intent(state, context, intent)
                self.assertEqual(state['intentDecisions']['period']['operation'], 'INHERIT' if inherited else 'SET')
                state.update(request='比较' + proposed + '的费用', followupContext={'mode': 'CONTINUE'})
                reconcile_period(state, {'intentDraft': {'targets': [{'periodText': proposed}]}})
                self.assertEqual('period' not in state['followupContext'].get('changedFields', []), inherited)

    def test_form_qualified_member_keeps_the_confirmed_expense_when_changing_scenario(self):
        from analysis_extension.scope_changes import confirmed_metric_intent, intent_context
        context = {'mode':'CONTINUE'}
        prior = {'metric':'服务费', 'form':'费用明细', 'scenario':'预计'}
        prior_scope = {'conditionId':'member', 'draft':{'dimensionHint':'成本项',
                       'selector':{'type':'VALUES','members':['服务费']}}, 'bindings':[{'dimCode':'COST'}]}
        state = {'previousQueryIntent':prior, 'inheritedDimensionScopes':[prior_scope]}
        for label in ('费用明细·服务费','成本项/服务费','费用明细 - 服务费'):
            intent = confirmed_metric_intent(state,context,{'metric':label,'scenario':'预算'})
            self.assertEqual(intent,{'metric':'服务费','scenario':'预算'})
            self.assertEqual(intent_context(state,context,intent)['changedFields'],['scenario'])
        cleared = confirmed_metric_intent(state, context, {'metric':'费用明细 · 服务费', 'form':None})
        self.assertEqual(cleared, {'metric':'服务费', 'form':None})
        self.assertEqual(intent_context(state, context, cleared)['changedFields'], ['form'])
        for patch in ({'metric':'费用明细·会议费'}, {'metric':'其他表·服务费'},
                      {'metric':'费用明细·服务费','form':'新表'}):
            self.assertEqual(confirmed_metric_intent(state,context,patch),patch)
        literal = {'metric':'费用明细-服务费','scenario':'预算'}
        self.assertEqual(confirmed_metric_intent({**state,'request':'改查“费用明细-服务费”的预算'},
                                                 context,literal),literal)

    def test_previous_comparison_amount_cannot_complete_a_new_single_scenario(self):
        from analysis_extension.source_views import stale_followup_fact_view
        state = {'mode':'DIRECT', 'releasedHistorySources':{'conditions':{'scenario':'预算','period':'2030年全年'}}}
        receipt = {'status':'SUCCEEDED','data':{'resultSets':[{'rows':[{
            'dimensions':{'MD_SCENE':'FORECAST'},'dataPeriod':'2030N0001','valueState':'PRESENT'}]}]}}
        cap = {'originalToolName':'execute_budget_query','request':{'basis':{'kind':'FACTS'}}}
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture',return_value=receipt):
            self.assertTrue(stale_followup_fact_view(state,cap,receipt))
            self.assertFalse(stale_followup_fact_view({**state,'comparisonPlan':{'items':['old','new']}},cap,receipt))
            row = receipt['data']['resultSets'][0]['rows'][0]
            row.update(dimensions={'MD_SCENE':'BUDGET'},valueState='NO_DATA',value=None)
            self.assertFalse(stale_followup_fact_view(state,cap,receipt))
            row['dataPeriod']='2029N0001'
            self.assertTrue(stale_followup_fact_view(state,cap,receipt))

    def test_replaced_direct_metric_uses_only_matching_frozen_amounts(self):
        from analysis_extension.source_views import stale_followup_fact_view

        result = {'context': {'formName': '费用表'}, 'resolvedTerms': [
            {'dimensionCode': 'MD_ITEM', 'term': '网络费', 'label': '线路费'}],
            'rows': [{'dataPeriod': '2031N0001', 'valueState': 'NO_DATA', 'value': None}]}
        receipt = {'status': 'SUCCEEDED', 'data': {'resultSets': [result]}}
        cap = {'originalToolName': 'execute_budget_query', 'request': {'basis': {'kind': 'FACTS'}}}
        followup = {'mode': 'DIRECT', 'queryTargets': ['t1'],
                    'followupContext': {'mode': 'CONTINUE', 'changedFields': ['metric']}}
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', return_value=receipt):
            for name, stale in [('运维费', True), ('线路费', False), ('网络费', False), ('费用表·线路费', False)]:
                with self.subTest(name=name):
                    state = {**followup, 'queryIntent': {'metric': name}}
                    self.assertEqual(stale_followup_fact_view(state, cap, receipt), stale)
            changed = {**followup, 'queryIntent': {'metric': '运维费'}}
            self.assertFalse(stale_followup_fact_view({**changed, 'comparisonPlan': {'items': ['a','b']}}, cap, receipt))
            self.assertFalse(stale_followup_fact_view(changed, {**cap, 'request': {'basis': {'kind': 'INTENT'}}}, receipt))

    def test_comparison_keeps_each_named_scenario_bound_to_its_native_history(self):
        from analysis_extension.dimension_scopes import inherit, scenario_target_choices, snapshot
        from analysis_extension.language_evidence import bind

        def confirmed(label, code):
            return {'draft': {'id': code, 'dimensionHint': '本期情景', 'sourceText': label,
                              'selector': {'type': 'VALUES', 'members': [label]}},
                    'confirmedSource': {'executionId': 'execution', 'querySessionId': 'session',
                                        'contextId': 'context', 'scopeId': code},
                    'bindings': [{'dimCode': 'MD_SCENE', 'valueDomain': 'SCENE',
                                  'condition': {'values': [code]}}], 'appliesToAllTargets': True}

        def run(question, records):
            prior = snapshot({'dimensionScopeCaptures': {'comparison': records}}, ['comparison'])
            turn = SimpleNamespace(state={'request': question, 'inheritedDimensionScopes': prior,
                                          'followupContext': {'mode': 'CONTINUE', 'contextRefs': ['comparison']}})
            operands = [('left', '预算数'), ('right', '实际数')]
            draft = {'targets': [{'id': target} for target, _ in operands],
                     'dimensionScopes': [{'id': target, 'dimensionHint': '情景', 'targetIds': [target],
                                          'selector': {'type': 'VALUES', 'members': [label]}}
                                         for target, label in operands]}
            chosen = scenario_target_choices(prior, draft, question)
            req = inherit(turn, {'question': question, 'intentDraft': draft}, current_scenarios=chosen)
            bind(turn, req)
            self.assertEqual(list(chosen.values()), [{'left', 'right'}])
            return [(s['targetIds'], s['selector']['members'], s['confirmedSource']['scopeId'])
                    for s in draft['dimensionScopes']]

        records = [confirmed('预算数', 'BUDGET'), confirmed('实际数', 'ACTUAL')]
        from analysis_extension.scope_changes import merge_intent
        state = {'previousQueryIntent': {'scenario': '实际数', 'population': '本单位'},
                 'request': '它的预算和实际分别是多少？', 'inheritedDimensionScopes': records}
        self.assertEqual(merge_intent(deepcopy(state), {'mode': 'CONTINUE'}, {}), {'population': '本单位'})
        self.assertEqual(merge_intent(deepcopy(state), {'mode': 'CONTINUE'}, {'scenario':'预算数'})['scenario'], '预算数')
        self.assertEqual(merge_intent({**state,'request':'这笔实际是多少？'}, {'mode':'CONTINUE'}, {})['scenario'], '实际数')
        custom = {**state, 'request': '比较复核和结算两列。', 'inheritedDimensionScopes': [
            confirmed('复核数','RECHECK'), confirmed('结算数','SETTLED')]}
        self.assertNotIn('scenario', merge_intent(custom, {'mode':'CONTINUE'}, {}))
        self.assertEqual(run('它的预算和实际分别是多少？', records),
                         [(['left'], ['预算数'], 'BUDGET'), (['right'], ['实际数'], 'ACTUAL')])
        for question, history in [('只看它的预算。', records),
                                  ('它的预算和实际分别是多少？', records + [confirmed('实际数', 'ACTUAL_OTHER')])]:
            with self.subTest(question=question, members=len(history)), self.assertRaises(AnalysisError):
                run(question, history)

    def test_named_plan_queries_use_individual_expenses_and_distinct_periods(self):
        from analysis_extension.allocation_evidence import task_allocation_window
        from analysis_extension.allocation_material import named_plan_requests
        question = '甲部门《经费表》这两项分别为话费、专线费。把各项 2030 年预算额度按 2029 年全年的实际占比拆成十二个月。'
        window = task_allocation_window(question, '2029年全年', None, None)
        self.assertEqual(window['quote'], '2029 年全年')
        annual, history = named_plan_requests(question, window, {'population': '甲部门'})
        self.assertEqual(annual['scope'], {'formNames': ['经费表'], 'periodRequest': {'kind': 'PERIOD', 'start': {'type':'YEAR', 'year':2030}}})
        self.assertEqual(history['scope']['periodRequest']['end'], {'type':'MONTH', 'year':2029, 'period':12})
        self.assertTrue(all(t['periodText'] == '2029 年全年' for t in history['intentDraft']['targets']))
        for request, scene in ((annual, '预算'), (history, '实际')):
            draft = request['intentDraft']
            self.assertEqual([t['businessPhrases'][0]['text'] for t in draft['targets']], ['话费', '专线费'])
            self.assertEqual([c['text'] for c in draft['sharedConditions']], [scene])
            self.assertEqual(draft['dimensionScopes'][0]['selector']['members'], ['甲部门'])
        self.assertNotIn('dimensionScopes', named_plan_requests(question, window, {'population':'乙部门'})[0]['intentDraft'])
        self.assertEqual(named_plan_requests(question, {**window, 'requestedMembers':['其他费用']}, {}), [])

    def test_revised_month_table_binds_its_own_actual_window(self):
        from analysis_extension.allocation_evidence import continues_allocation, requested_allocation_history, task_allocation_window
        question = '还是本部的这两项和年度额度，再给我完整月表。按自己2026年前11个月的实际支出拆，跟历史版比绝对变动。'
        self.assertTrue(continues_allocation(question))
        self.assertEqual(len(requested_allocation_history(question)['periods']), 11)
        self.assertIsNone(requested_allocation_history('看一下2026年前11个月的实际月表'))
        old = {'quote': '2025年全年', 'periods': [f'2025Y{n:04d}' for n in range(1,13)]}
        self.assertEqual(task_allocation_window(question, None, None, old)['periods'][-1], '2026Y0011')
        with self.assertRaisesRegex(AnalysisError, '本轮明确指定'):
            task_allocation_window(question, old['quote'], None, old)

    def test_actual_operand_matches_each_member_and_fixed_coordinates(self):
        from analysis_extension.allocation_material import current_actuals, source_selections
        q = {'bindingRef':'表','measureCode':'金额','dimensions':{'org':'甲','cost':'A','DATATIME':'2027N0001','MD_SCENE':'BUDGET'}}
        def row(index, month, value=None, **dims):
            return {**q,'factId':str(index),'captureRef':'cap','batchId':'batch','stepId':'s','columnName':'m',
                    'rowIndex':index,'value':value,'valueState':'PRESENT' if value is not None else 'NO_VALUE',
                    'dimensions':{**q['dimensions'],'DATATIME':month,'MD_SCENE':'ACTUAL',**dims}}
        months = ['2026Y0001','2026Y0002']
        actual = [row(0, months[0], 0), row(1, months[1])]
        unrelated = [row(2, months[0], 10, org='乙'), row(3, '2025Y0001', 99)]
        picked = current_actuals(actual + unrelated, [q], 'cost', months, 'ACTUAL')
        self.assertEqual(source_selections(picked,'cost')[0]['rowIndices'], [0,1])
        for records in (actual[:1] + unrelated, actual + [row(4, months[1])]):
            with self.assertRaisesRegex(AnalysisError, '尚未唯一覆盖'):
                current_actuals(records, [q], 'cost', months, 'ACTUAL')

    def test_historical_quota_cannot_supply_another_forms_or_units_actuals(self):
        from analysis_extension.allocation_material import history_request
        quota = {'taskName':'年度编制','formName':'管理费用','dimensionNames':{'MD_ORG':'本部'},
                 'context':{'sourceId':'budget','snapshotId':'published'}}
        window = {'quote':'2026年前2个月','periods':['2026Y0001','2026Y0002']}
        def draft(**intent):
            return history_request([quota], ['服务费'], window, intent)
        source, request = draft(population='本部', form='《管理费用》')
        self.assertEqual(source, quota['context'])
        for confirmed in ('年度编制','管理费用','本部','服务费',window['quote']):
            self.assertIn(confirmed, request['question'])
        self.assertIsNone(draft(population='分部'))
        self.assertIsNone(draft(form='销售费用'))

    def test_missing_first_plan_months_use_the_confirmed_annual_members(self):
        import asyncio
        from unittest.mock import AsyncMock
        from analysis_extension.allocation_evidence import requested_allocation_history
        from analysis_extension.allocation_material import recover_history
        question = '把年度额度拆到各月，按各项2025年全年的实际支出节奏给月表。'
        window = requested_allocation_history(question)
        service = SimpleNamespace(turn=SimpleNamespace(state={'request': question}), allocation_reader=object())
        spec = {'annualPeriod':'2027年','annualScenario':'BUDGET','members':['A'],'memberDimension':'cost','historyScenario':'ACTUAL'}
        def quota(member):
            return {'ref':'row-'+member,'valueState':'PRESENT','value':'10','bindingRef':'表','measureCode':'金额',
                    'dimensions':{'cost':member,'MD_SCENE':'BUDGET','DATATIME':'2027N0001'}}
        with patch('analysis_extension.allocation_material.actual_inputs', new_callable=AsyncMock) as acquire:
            acquire.return_value = {'actualCount':12}
            self.assertEqual(asyncio.run(recover_history(service,spec,window,[quota('A'),quota('B')])), {'actualCount':12})
            self.assertEqual([r['ref'] for r in acquire.await_args.args[1]], ['row-A'])
            self.assertIsNone(asyncio.run(recover_history(service,spec,{'periods':['2026Y0001']},[quota('A')])))
            self.assertEqual(acquire.await_count,1)

    def test_monthly_members_recover_unambiguous_business_row_headings(self):
        from analysis_extension.allocation_evidence import annual_member_names
        rows = [dict(bindingRef='费用表', measureCode='金额', dimensions={'cost':c,'year':'2027'},
                     headers=[label,'2027年','预算数']) for c,label in [('a',' 移动费'),('b','固定费')]]
        self.assertEqual(annual_member_names(rows,'cost'), {'a':'移动费','b':'固定费'})
        rows[1]['dimensions']['year'] = '2026'
        self.assertEqual(annual_member_names(rows,'cost'), {'a':'a','b':'b'})

    def test_published_month_matrix_must_agree_with_verified_members(self):
        from decimal import Decimal
        from analysis_extension.allocation_evidence import verify_detail_tables
        periods = [f'2027Y{i:04}' for i in range(1, 13)]
        plan = {'pythonRunRef': 'calculation', 'outputKind': 'TABLE'}
        columns = [{'name': 'item', 'type': 'STRING'}] + [
            {'name': p, 'label': f'{i}月'} for i, p in enumerate(periods, 1)]
        matrix = {**plan, 'columns': columns, 'rows': [
            {'item': name, **dict.fromkeys(periods, value)} for name, value in [('甲', 2), ('乙', 3), ('合计', 5)]]}
        parent = {'total': {'dimensionNames': {'cost': '费用'}}}
        total = {('total', p): Decimal(5) for p in periods}
        with self.assertRaisesRegex(AnalysisError, '分月明细'):
            verify_detail_tables([plan, matrix], plan, 'cost', parent, total)
        verify_detail_tables([plan], plan, 'cost', parent, total)
        detail = {m: {'dimensionNames': {'cost': m}} for m in ('甲', '乙')}
        amounts = {(m, p): Decimal(v) for m, v in [('甲', 2), ('乙', 3)] for p in periods}
        verify_detail_tables([plan, matrix], plan, 'cost', detail, amounts)
        matrix['rows'][0][periods[0]] = 3
        matrix['rows'][1][periods[0]] = 2
        with self.assertRaisesRegex(AnalysisError, '分月明细'):
            verify_detail_tables([plan, matrix], plan, 'cost', detail, amounts)

    def test_compiled_monthly_plan_checks_real_members_and_own_history(self):
        from analysis_extension.monthly_plan import compile_plan, history_retry_plan
        from analysis_extension.python_program import evaluate
        from analysis_extension.python_products import products
        from analysis_extension.allocation_evidence import verify_allocation
        periods = [f'2025Y{m:04}' for m in range(1, 13)]
        def fact(member, period, scenario, value):
            return {'ref': member+period, 'value': str(value), 'valueState': 'PRESENT', 'unit': '元',
                    'bindingRef': 'form', 'sourceMeasureCode': 'amount',
                    'dimensions': {'cost': member, 'MD_SCENE': scenario, 'DATATIME': period, 'MD_ORG':'o'},
                    'dimensionNames': {'cost': member.upper()}}
        inputs = [fact(m, '2027N0001', 'BUDGET', 78) for m in 'ab']
        inputs += [fact(m, p, 'ACTUAL', i+1) for m in 'ab' for i,p in enumerate(periods)]
        refs = [v['ref'] for v in inputs]
        def calculate(spec, window):
            basis, code = compile_plan(spec, window, inputs)
            outputs = products(evaluate(code, inputs, None), {r['ref']:r for r in inputs}, refs, 'org', 'run')
            return verify_allocation(basis, window, inputs, outputs), outputs
        spec = {'annualPeriod':'2027N0001','annualScenario':'BUDGET','members':['A','b'],'memberDimension':'cost',
                'historyScenario':'ACTUAL','method':'HISTORY_SHARE','places':0}
        window = {'quote':'2025年全年', 'periods':periods}
        proof, output = calculate(spec, window)
        self.assertEqual((proof['monthlyPositions'], proof['historyPositions'],proof['places']), (24,24,0))
        self.assertEqual(output[0]['rows'][-1]['values']['m1'], '12')
        basis, _ = compile_plan(spec, window, inputs)
        retry = history_retry_plan(basis, window, inputs)
        self.assertEqual((retry['members'], retry['places']), (['a','b'],0))
        self.assertEqual(calculate(retry, window)[0]['annualScopes'], proof['annualScopes'])
        mixed = [dict(r) for r in inputs]
        mixed[0]['value'] = '120000'
        for row in mixed[2:14]:
            row['value'] = '10000'
        mixed[2].update(value='1',unit='万元')
        basis, code = compile_plan(spec, window, mixed)
        outputs = products(evaluate(code,mixed,None),{r['ref']:r for r in mixed},refs,'org','mixed')
        verify_allocation(basis,window,mixed,outputs)
        self.assertTrue(all(row['values']['m1']=='10000' for row in outputs[0]['rows']))
        rules = [{'member':m,'weights':[1]*12} for m in 'ab']
        with self.assertRaisesRegex(AnalysisError,'历史占比'):
            verify_allocation({**basis,'rules':rules},window,mixed[:2],outputs)
        from analysis_extension.budget_allocation import remaining_forecast
        from decimal import Decimal
        forecast = fact('a','2025N0001','FORECAST',120000)
        actuals = mixed[2:13]
        for rule in ({}, {'aggregation':'LAST'}):
            with self.assertRaisesRegex(ValueError, '按月累加'):
                remaining_forecast({**forecast, **rule},actuals,actual_scenario='ACTUAL',target_period='2025Y0012')
        forecast['periodAggregation'] = {'method':'SUM','ruleSource':'observation/A1'}
        dec = remaining_forecast(forecast,actuals,actual_scenario='ACTUAL',target_period='2025Y0012')
        self.assertEqual((dec['value'],dec['dimensions']['MD_SCENE'],len(dec['inputRefs'])),(Decimal(10000),'FORECAST',12))
        with self.assertRaises(ValueError):
            remaining_forecast(forecast,actuals[:-1],actual_scenario='ACTUAL',target_period='2025Y0012')
        self.assertIsNone(history_retry_plan(basis, window, inputs[:-1]))
        self.assertIsNone(history_retry_plan({**basis,'method':'GUIDED'}, window, inputs))
        guided = {**spec, 'method':'GUIDED','rules':[{'member':'B','weights':[0]*5+[1]+[0]*5+[1]}],
                  'missingMonthWeight':'OBSERVED_MEAN'}
        window = {'quote':'2025年前11个月', 'periods':periods[:-1]}
        proof, output = calculate(guided, window)
        self.assertEqual((proof['historyPositions'],proof['fixedRuleMembers']),(11,1))
        self.assertEqual(output[0]['rows'][-1]['values']['m2'], '39')
        inputs.pop(2)
        with self.assertRaisesRegex(AnalysisError, '缺少历史月份'):
            compile_plan(guided,window,inputs)

    def test_switch_and_compare_the_same_metric_have_different_coverage(self):
        draft = {'items': [{'terms': ['费用'], 'scenario': s} for s in ('预计数', '预算数')]}
        turn = SimpleNamespace(state={'request': '改看这笔费用的预算数'})
        with self.assertRaisesRegex(AnalysisError, '单项目标'):
            make_plan(turn, draft)
        turn.state['request'] = '改看这笔费用的预算数，与预计数差多少？'
        self.assertEqual(len(make_plan(turn, draft)['items']), 2)

    def test_cutoff_and_reported_months_determine_which_forecast_is_identifiable(self):
        from decimal import Decimal
        from analysis_extension.budget_allocation import remaining_forecast
        def row(period, scene, amount):
            return {'ref':period+scene, 'bindingRef':'task|form', 'sourceMeasureCode':'amount', 'unit':'元',
                    'dimensions':{'DATATIME':period,'MD_SCENE':scene,'ORG':'unit','FEE':'tel'},
                    'valueState':'PRESENT' if amount is not None else 'NO_DATA', 'value':amount}
        months = [f'2026Y{n:04}' for n in range(1,13)]
        annual = dict(row('2026N0001','FORECAST','120000.48'),periodAggregation={'method':'SUM','ruleSource':'app/cell'})
        actual = [row(m, 'ACTUAL','10000.01') for m in months[:9]]
        def forecast(rows=actual, **kwargs):
            return remaining_forecast(annual,rows,actual_scenario='ACTUAL',as_of_period=months[8],**kwargs)
        quarter = forecast(target_period='2026J0004')
        self.assertEqual((quarter['value'],quarter['periods'],quarter['dimensions']['DATATIME']),
                         (Decimal('30000.39'),months[9:],'2026J0004'))
        self.assertEqual(quarter['dimensions']['MD_SCENE'],'FORECAST')
        filed = row(months[9],'FORECAST','8000.08')
        pair = forecast(target_period=months[10:],monthly_forecasts=[filed])
        self.assertEqual(pair['value'],Decimal('22000.31'))
        self.assertNotIn('DATATIME',pair['dimensions'])
        self.assertEqual(set(pair['inputRefs']),{annual['ref'],filed['ref'],*(r['ref'] for r in actual)})
        direct = forecast([],target_period=months[9],monthly_forecasts=[filed])
        self.assertEqual((direct['value'],direct['method'],direct['inputRefs']),(Decimal('8000.08'),'FILED_FORECAST',[filed['ref']]))
        with self.assertRaisesRegex(ValueError,'合计'):
            forecast(target_period=months[9])
        with self.assertRaises(ValueError):
            forecast(actual[:-1] + [row(months[8],'ACTUAL',None)])
        with self.assertRaises(ValueError):
            forecast(actual + [actual[0]])
        ytd = dict(row(months[8],'ACTUAL','90000.09'), periodMode='YEAR_TO_DATE')
        self.assertEqual(forecast(actual_ytd=ytd)['value'],quarter['value'])
        self.assertEqual(forecast(actual_ytd=ytd)['inputRefs'],[annual['ref'],ytd['ref']])
        for change in ({'periodMode':'MONTH'}, {'amountCoverage':'SUBTOTAL'},
                       {'dimensions':dict(ytd['dimensions'],ORG='other')}):
            with self.assertRaises(ValueError):
                forecast(actual_ytd={**ytd,**change})
        may = remaining_forecast(annual,actual[:5],actual_scenario='ACTUAL',as_of_period=months[4])
        self.assertEqual((may['value'],may['periods']),(Decimal('70000.43'),months[5:]))
        with self.assertRaises(ValueError):
            remaining_forecast(dict(annual,periodAggregation={'method':'LAST','ruleSource':'app'}),actual,
                               actual_scenario='ACTUAL',as_of_period=months[8])

    def test_operand_roles_allow_semantic_phrasing_without_switch_verbs(self):
        operands = {'items':[{'terms':['通讯费'],'scenario':s} for s in ('预算数','预计数')]}
        for question in ('那预算呢？','我想看预算口径的数','服务费改为查看预算数'):
            turn = SimpleNamespace(state={'request':question})
            with self.assertRaisesRegex(AnalysisError,'单项目标'):
                make_plan(turn,operands,target_scene='预算数')
        question = '预算比刚才的数高多少？'
        # The dialogue can bind its last returned value. A relation alone cannot identify
        # the second scene as FORECAST in a conversation that has no such result.
        with self.assertRaisesRegex(AnalysisError,'上轮原值'):
            make_plan(SimpleNamespace(state={'request':question}),
                      {**operands,'relationQuote':question},target_scene='预算数')
        both = '预算比预计高多少？'
        plan = make_plan(SimpleNamespace(state={'request':both}), {**operands,'relationQuote':both})
        self.assertEqual(len(plan['items']),2)
        with self.assertRaises(AnalysisError):
            make_plan(SimpleNamespace(state={'request':question}),{**operands,'relationQuote':'虚构引用'})

    def test_period_and_scenario_can_both_quote_the_full_year(self):
        from analysis_extension.query_comparison import _bind_operand_scene
        operand = {'scenario':'全年预计','periodText':'2031年全年预计',
                   'periodRequest':{'kind':'PERIOD','start':{'type':'YEAR','year':2031}}}
        native = deepcopy(operand)
        _bind_operand_scene(operand,'比较两家单位 2031 年全年预计。',False)
        self.assertEqual(operand['scenario'],'预计数')
        _bind_operand_scene(native,'比较两家单位 2031 年的「全年预计」情景。',False)
        self.assertEqual(native['scenario'],'全年预计')

    def test_failed_split_needs_full_member_on_each_corrected_source(self):
        question = '查2026年材料及服务费的预计'
        plan = {'items': [{'id':'a', 'terms':['材料']}, {'id':'b', 'terms':['服务费']}],
                'runs': [{'items':['a','b'], 'refs':['failed']}]}
        common = {'originalToolName':'execute_budget_query','turnKey':'k','connectionFingerprint':'origin'}
        req = {'question':question,'intentDraft':{'targets':[{'id':'member'}]}}
        name = {'term':'材料及服务费','label':'材料及服务费','objectCode':'f','baseDataCode':'D'}
        result = {'rows':[{'value':10}], 'resolvedTerms':[name]}
        identity = {'context':{'contextId':'ctx'},'querySessionId':'qs'}
        ok = {**identity,'status':'SUCCEEDED','data':{'complete':True,'resultSets':[result,deepcopy(result)]}}
        fail = {**identity,'status':'FAILED','error':{'code':'QUERY_DRAFT_INCOMPLETE'}}
        caps = {k:{**common,'captureRef':k,'request':req,'response':v} for k,v in [('failed',fail),('corrected',ok)]}
        turn = SimpleNamespace(state={'request':question,'turnKey':'k','queryCaptureRefs':list(caps)},
            service=SimpleNamespace(owner='u',store=SimpleNamespace(get_capture=lambda owner,ref:caps[ref])))
        with patch('analysis_extension.adapters.budget_v2.budget_receipt', side_effect=lambda v:v), patch(
                'analysis_extension.adapters.budget_v2.receipt_from_capture',side_effect=lambda c:c['response']):
            self.assertEqual(corrected_member_target(turn, plan), 'member')
            fail['error']['code'] = 'BUDGET_TARGET_UNRESOLVED'
            fail['data'] = {'unresolvedGroups':[{'code':'TARGET_DISCOVERY_UNRESOLVED'}]}
            for item in plan['items']:
                item['terms'].append(name['label'])
            self.assertEqual(corrected_member_target(turn, plan), 'member')
            fail['data']['unresolvedGroups'][0]['code'] = 'SOURCE_UNAVAILABLE'
            self.assertIsNone(corrected_member_target(turn, plan))
            fail['error']['code'] = 'QUERY_DRAFT_INCOMPLETE'
            plan['items'][1]['form'] = '另一张表'
            self.assertIsNone(corrected_member_target(turn, plan))
            del plan['items'][1]['form']
            with patch.dict(ok['data']['resultSets'][1]['resolvedTerms'][0], objectCode='other'):
                self.assertIsNone(corrected_member_target(turn, plan))
            with patch.dict(ok['data']['resultSets'][1]['resolvedTerms'][0], baseDataCode='另一个维度'):
                self.assertIsNone(corrected_member_target(turn, plan))
            # Separate published forms may use the same label for different accounting coordinates.
            for index, source in enumerate(ok['data']['resultSets']):
                source['context'] = {'formName': f'来源{index}', 'target': {'formBindingKey': f'task/view-{index}'}}
                source['resolvedTerms'][0]['baseDataCode'] = f'cost-{index}'
                source['rows'] = [{'dimensions': {f'cost-{index}':'f'}, 'originRefs': [f'cell-{index}'],
                                   'valueState': 'PRESENT' if index == 0 else 'NO_DATA', 'value': 10 if index == 0 else None}]
            self.assertEqual(corrected_member_target(turn, plan), 'member')
            alternate = ok['data']['resultSets'][1]
            with patch.dict(alternate['context'], formName='来源0'):
                self.assertIsNone(corrected_member_target(turn, plan))
            with patch.dict(alternate['context']['target'], formBindingKey='task/view-0'):
                self.assertIsNone(corrected_member_target(turn, plan))
            with patch.dict(alternate['rows'][0], dimensions={'cost-1': 'wrong'}):
                self.assertIsNone(corrected_member_target(turn, plan))
            ok['data']['resultSets'][1]['resolvedTerms'] = []
            self.assertIsNone(corrected_member_target(turn, plan))

            months = ['2026Y0001','2026Y0002']
            rows = [{'factId':p, 'dimensions':{'D':'f','DATATIME':p}, 'dataPeriod':p, 'measureCode':'M',
                     'value':'10','valueType':'DECIMAL_STRING','unit':'元','valueState':'PRESENT'} for p in months]
            group = {'period':'2026J0001','dimensions':{'D':'f','DATATIME':'2026J0001'},'measureCode':'M',
                     'sourceFactIds':months,'method':'SUM','ruleSource':'obs/sum','value':'20','unit':'元',
                     'missingPeriods':['2026Y0003'],'coverage':'PARTIAL'}
            ok['status'] = 'PARTIAL'
            ok['data'] = {'complete':False,'unresolvedGroups':[{'code':'PERIOD_GROUP_INCOMPLETE','diagnostics':group}],
                          'resultSets':[{'rows':rows,'resolvedTerms':[name],'context':{'dataPeriodSelection':{
                              'requestedPeriods':['2026J0001'],'requestedGrain':'J','periodGroups':[group]}}}]}
            self.assertEqual(corrected_member_target(turn, plan), 'member')
            ok['data']['unresolvedGroups'][0]['code'] = 'SOURCE_UNAVAILABLE'
            self.assertIsNone(corrected_member_target(turn, plan))

    def test_dated_split_retries_do_not_hide_a_corrected_native_member_or_drop_another_request(self):
        question = '查询华东《费用预算》线路及接入费 2027 年全年预计。'
        form, pieces = '费用预算', ['线路','接入费']
        items = [{'id':str(i),'terms':[form,piece]} for i,piece in enumerate(pieces)]
        plan = {'items':items,'runs':[{'items':['0','1'],'refs':['original']}]}
        context = {'contextId':'ctx','sourceId':'src','snapshotId':'version','schemaHash':'schema'}
        cap = {'originalToolName':'execute_budget_query','turnKey':'key','connectionFingerprint':'connection'}
        scope = {'formNames':[form],'periodRequest':{'kind':'PERIOD','start':{'type':'YEAR','year':2027}}}
        def query(labels, period, shared):
            targets = [{'id':str(i),'businessPhrases':[{'text':label}],'periodText':period} for i,label in enumerate(labels)]
            selected = {'id':'org','dimensionHint':'机构','selector':{'type':'VALUES','members':['华东']},
                        'targetIds':[t['id'] for t in targets]}
            return {'question':question,'scope':deepcopy(scope),'intentDraft':{'targets':targets,'dimensionScopes':[selected],
                    'sharedConditions':[{'text':s} for s in shared]}}
        member = {'term':'线路及接入费','label':'线路及接入费','objectCode':'101','baseDataCode':'费用科目'}
        result_set = {'rows':[{'value':300}], 'context':{'formName':form}, 'resolvedTerms':[member]}
        rows = {}
        def capture(ref, request, **receipt):
            rows[ref] = {**cap,'captureRef':ref,'request':request,'response':{**receipt,'context':context}}
        failed = query(pieces,'2027 年全年预计',['华东'])
        capture('original', failed, status='FAILED',error={'code':'QUERY_DRAFT_INCOMPLETE'})
        capture('retry', {**deepcopy(failed), 'selection':'CELLS', 'basis':{'kind':'INTENT'}},
                status='FAILED',error={'code':'QUERY_DRAFT_PERIOD_UNRESOLVED'})
        capture('complete', query([member['label']],'2027 年全年',['华东','预计']),status='SUCCEEDED',
                data={'complete':True,'resultSets':[result_set]})
        turn = SimpleNamespace(state={'request':question,'turnKey':'key','queryCaptureRefs':list(rows)},
                service=SimpleNamespace(owner='u',store=SimpleNamespace(get_capture=lambda owner,ref:rows[ref])))
        with patch('analysis_extension.adapters.budget_v2.budget_receipt',side_effect=lambda response:response), patch(
                'analysis_extension.adapters.budget_v2.receipt_from_capture',side_effect=lambda record:record['response']):
            self.assertEqual(corrected_member_target(turn,plan), '0')
            for record in rows.values():
                record['request']['intentDraft'].pop('dimensionScopes')
            self.assertEqual(corrected_member_target(turn,plan), '0')
            for record in rows.values():
                targets = record['request']['intentDraft']['targets']
                record['request']['intentDraft']['dimensionScopes'] = [{
                    'id':'org', 'dimensionHint':'机构', 'selector':{'type':'VALUES','members':['华东']},
                    'targetIds':[target['id'] for target in targets]}]
            for field, changed in [('scope',{'formNames':['另一张表']}),('purpose','ANALYZE'),
                                   ('basis', {'kind':'FACTS'}), ('selection','FULL_FORM')]:
                with patch.dict(rows['retry']['request'],{field:changed}):
                    self.assertIsNone(corrected_member_target(turn,plan))
            with patch.dict(rows['retry']['request']['intentDraft']['dimensionScopes'][0]['selector'],members=['华南']):
                self.assertIsNone(corrected_member_target(turn,plan))
            with patch.dict(rows['retry']['request']['intentDraft']['targets'][0],periodText='2026 年全年预计'):
                self.assertIsNone(corrected_member_target(turn,plan))
            with patch.dict(result_set['context'],formName='另一张表'):
                self.assertIsNone(corrected_member_target(turn,plan))
            with patch.dict(rows['retry']['response']['error'],code='SOURCE_UNAVAILABLE'):
                self.assertIsNone(corrected_member_target(turn,plan))

    def test_annual_target_and_history_window_require_independent_calendar_evidence(self):
        self.assertEqual(annual_caption_year('2026 年全年'), 2026)
        self.assertIsNone(annual_caption_year('2026年全年销售额'))
        state = {'mode':'ANALYSIS','request':'按2026年前11个月实际编2027年预算',
                 'allocationHistory':{'periods':['2026Y0001','2026Y0011'],'quote':'2026年前11个月'}}
        request = {'selection':'CELLS','intentDraft':{'targets':[{'id':'t','periodText':'2027年'}]}}
        self.assertEqual(allocation_period_batch(state,request)['peers'][0]['periodText'],'2026年前11个月')
        original = '现在要编2027年的月度预算。再按2026年前11个月的实际支出节奏拆月。'
        native_default = {k:v for k,v in request.items() if k != 'selection'}
        peer, = allocation_period_batch({**state, 'request':original},native_default)['peers']
        self.assertEqual((peer['periodText'],peer['scenario']),('2026年前11个月','实际'))
        self.assertIsNone(allocation_period_batch(state,{**native_default,'selection':'FULL_FORM'}))
        request['intentDraft']['targets'][0]['periodText']='2026年前11个月'
        self.assertEqual(allocation_period_batch(state,request)['peers'][0]['periodText'],'2027年')
        request['scope']={'periodRequest':{'start':{'year':2027}}}
        self.assertIsNone(allocation_period_batch(state,request))
        self.assertIsNone(allocation_period_batch({**state,'mode':'DIRECT'},request))
    def test_each_historical_operand_has_its_own_native_period(self):
        from analysis_extension.allocation_evidence import declared_months
        question = '把2032年预算按2029年、2030年前11个月的实际节奏分月。'
        window = declared_months(['2029年', '2030年前11个月'], question)
        state = {'mode':'ANALYSIS', 'request':question, 'allocationHistory':window}
        for active, expected in [('2032年', {'2029年','2030年前11个月'}),
                                 ('2029年', {'2032年','2030年前11个月'}),
                                 ('2030年前11个月', {'2032年','2029年'})]:
            with self.subTest(active=active):
                request = {'intentDraft':{'targets':[{'id':'otherPeriod1','periodText':active}]}}
                batch = allocation_period_batch(state,request)
                self.assertEqual({p['periodText'] for p in batch['peers']},expected)
                self.assertEqual(len({*batch['targetIds'], *(p['targetId'] for p in batch['peers'])}),3)

    def test_actual_quarter_range_has_the_same_cutoff_as_the_corresponding_months(self):
        from analysis_extension.query_comparison import make_plan
        from analysis_extension.forecast_delivery import closing_calendar
        question = '取2032年全年预计和前三季度实际，计算四季度预计。'
        turn = SimpleNamespace(state={'request':question})
        year = {'type':'YEAR','year':2032}
        def quarter(n):
            return {'type':'QUARTER','year':2032,'period':n}
        declaration = {'calculation':'REMAINING_FORECAST','calculationQuote':'计算四季度预计','items':[
            {'terms':['费用'],'scenario':'预计','periodText':'2032年','periodRequest':{'kind':'PERIOD','start':year}},
            {'terms':['费用'],'scenario':'实际','periodText':'前三季度','periodRequest':{'kind':'RANGE','start':quarter(1),'end':quarter(3)}},
            {'terms':['费用'],'scenario':'预计','periodText':'四季度','periodRequest':{'kind':'PERIOD','start':quarter(4)}}]}
        plan = make_plan(turn, declaration)
        def calendar(actual, residual=None):
            example = deepcopy(plan)
            example['items'][1]['periodRequest'] = actual
            if residual is not None:
                example['items'][2]['periodRequest'] = residual
            return closing_calendar({**turn.state,'comparisonPlan':example})
        self.assertEqual(calendar(plan['items'][1]['periodRequest']), (2032,9))
        self.assertEqual(calendar({'kind':'YEAR_TO_DATE','end':quarter(3)}), (2032,9))
        self.assertEqual(calendar({'kind':'RANGE','start':{**year,'type':'MONTH','period':1},
                                   'end':{**year,'type':'MONTH','period':9}}),(2032,9))
        for start, end in ((quarter(2),quarter(3)),(quarter(1),{**quarter(3),'year':2033})):
            self.assertIsNone(calendar({'kind':'RANGE','start':start,'end':end}))
        self.assertIsNone(calendar(plan['items'][1]['periodRequest'],{'kind':'PERIOD','start':quarter(3)}))

    def test_declared_closing_calculation_is_bound_to_actual_months_and_forecast_year(self):
        from analysis_extension.forecast_delivery import closing_calendar
        statement = '结合本年预计与上半年开支，余下的半年还留有多少。'
        year = {'type':'YEAR','year':2032}
        month = {'type':'MONTH','year':2032}
        plan = {'calculation':'REMAINING_FORECAST','calculationQuote':'余下的半年还留有多少',
                'items':[{'terms':['甲费用'],'scenario':'预计','periodRequest':{'kind':'PERIOD','start':year}},
                         {'terms':['甲费用'],'scenario':'实际','periodRequest':{'kind':'RANGE','start':{**month,'period':1},
                                                                           'end':{**month,'period':6}}}]}
        state = {'request':statement,'comparisonPlan':plan}
        self.assertEqual(closing_calendar(state),(2032,6))
        for key, value in [('terms',['乙费用']),('scenario','预算'),('periodRequest',{'kind':'PERIOD','start':year})]:
            with self.subTest(key=key):
                bad = deepcopy(plan)
                bad['items'][1][key] = value
                self.assertIsNone(closing_calendar({**state,'comparisonPlan':bad}))
        self.assertIsNone(closing_calendar({**state,'executionPolicy':{'computations':False}}))


    def test_monthly_plan_uses_each_confirmed_operand_before_inheriting_prior_year(self):
        from analysis_extension.scope_changes import reconcile_period

        state = {'request': '编制 2029 年的月度预算，参考 2027 年全年的实际发生额',
                 'mode': 'ANALYSIS', 'previousQueryIntent': {'period': '2028年全年'},
                 'allocationHistory': {'quote': '2027 年全年', 'periods': [f'2027Y{m:04}' for m in range(1, 13)]},
                 'followupContext': {'mode': 'CONTINUE', 'changedFields': []}}
        for caption, keep in [('2029年', True), ('2027年全年', True), ('2030年', False)]:
            for previous in (state['previousQueryIntent'], {}):
                with self.subTest(caption=caption, previous=previous):
                    selected = {**deepcopy(state), 'previousQueryIntent': previous}
                    request = {'intentDraft': {'targets': [{'id': 'fee', 'periodText': caption}]}}
                    reconcile_period(selected, request)
                    self.assertEqual('period' in selected['followupContext']['changedFields'], keep)
        current = deepcopy(state)
        current['request'] = '这笔费用当年的实际发生额是多少？'
        reconcile_period(current, {'intentDraft': {'targets': [{'id': 'fee', 'periodText': '2029年'}]}})
        self.assertNotIn('period', current['followupContext']['changedFields'])

    def test_monthly_allocation_inherits_period_grouping_for_history_but_reads_annual_quotas(self):
        from analysis_extension.followup_scope import _inherit_business_request

        turn = SimpleNamespace(state={
            'mode': 'ANALYSIS', 'request': '编制2027年预算，按2025年全年实际支出节奏分月',
            'allocationHistory': {'quote': '2025年全年', 'periods': [f'2025Y{m:04}' for m in range(1, 13)]},
            'queryIntent': {'grouping': '月度'}, 'followupContext': {'mode': 'NEW'},
        })

        def read(period, **extra):
            request = {'intentDraft': {'targets': [{'id': 'fee', 'periodText': period}]}, **extra}
            return _inherit_business_request(turn, None, request)

        quota = read('2027年')
        self.assertNotIn('groupBy', quota)
        self.assertEqual(quota['scope']['periodRequest'], {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': 2027}})
        self.assertEqual(read('2025年全年')['groupBy'], ['月度'])
        self.assertEqual(read('2027年1月')['groupBy'], ['月度'])
        self.assertEqual(read('2027年', groupBy=['季度'])['groupBy'], ['季度'])
        self.assertEqual(read('2027年', groupBy=[])['groupBy'], [])
        turn.state['queryIntent']['grouping'] = '机构'
        self.assertEqual(read('2027年')['groupBy'], ['机构'])

    def test_a_location_failure_is_not_a_confirmed_composition_boundary(self):
        state = {'objectives':[{'objectiveRef':'o','role':'PRIMARY','capability':'DATA_COMPOSITION'}],
                 'materialBoundaries':[{'factRef':'f','role':'PRIMARY','status':'NO_TARGET_CELL'}]}
        row, = coverage(state, {'facts':[]})
        self.assertEqual((row['boundaryRefs'],row['missingTargets']),([],1))
        state['budgetFormObjectiveFacts']={'o':['f']}
        row, = coverage(state, {'facts':[{'factId':'f','formulaStatus':'NOT_CONFIGURED'}]})
        self.assertEqual(row['boundaryRefs'],['f'])
        self.assertNotIn('missingTargets',row)

    def test_monthly_material_read_uses_its_own_year_and_preserves_explicit_scenarios(self):
        from analysis_extension.dimension_scopes import inherit, snapshot
        question = '要编 2027 年的月度预算。请按 2025 年全年的实际支出节奏分月。'
        def scope(term):
            return {'draft':{'id':term, 'dimensionHint':'本期情景', 'targetIds':[], 'sourceText':term,
                             'selector':{'type':'VALUES','members':[term]}},
                    'bindings':[{'dimCode':'MD_SCENE','valueDomain':'SCENE'}], 'appliesToAllTargets':True}
        prior = snapshot({'dimensionScopeCaptures':{'old':[scope('预算'), scope('实际数')]}}, ['old'])
        state = {'mode':'ANALYSIS','request':question, 'inheritedDimensionScopes':prior,
                 'allocationHistory':{'periods':['2025Y0001','2025Y0012'], 'quote':'2025 年全年'}}
        def request(year, explicit=()):
            return {'question':question,'intentDraft':{'targets':[{'id':'费用','periodText':f'{year}年',
                    'businessPhrases':[{'text':'费用'}]}], 'dimensionScopes':list(explicit)}}
        for year, scenario in ((2027,'预算'), (2025,'实际')):
            item = request(year)
            bind_allocation_scenario(state, item)
            resolved = inherit(SimpleNamespace(state=deepcopy(state)), item)['intentDraft']
            self.assertEqual(resolved['targets'][0]['businessPhrases'][-1]['text'], scenario)
            self.assertEqual(resolved['dimensionScopes'], [])
        explicit = {'id':'current','dimensionHint':'本期情景','targetIds':['费用'],
                    'selector':{'type':'VALUES','members':['预算']}}
        item = request(2027, [explicit])
        bind_allocation_scenario(state, item)
        self.assertEqual(inherit(SimpleNamespace(state=deepcopy(state)), item)['intentDraft']['dimensionScopes'], [explicit])
        mixed = {**state,'request':'编2027年预算与实际的对照，参考2025年实际。'}
        item = request(2027)
        item['question'] = mixed['request']
        bind_allocation_scenario(mixed, item)
        with self.assertRaises(AnalysisError) as err:
            inherit(SimpleNamespace(state=mixed), item)
        self.assertEqual(err.exception.code,'FOLLOWUP_DIMENSION_SCOPE_AMBIGUOUS')

    def test_regroup_uses_only_the_previous_delivered_primary_population(self):
        from analysis_extension.followup_scope import regroup_subject
        primary = lambda batch: {'batchId': batch, 'role': 'PRIMARY'}
        history = [
            {'kind': 'DELIVERED', 'contextRef': 'second-level', 'subjectScope': {'selections': [primary('eleven')]}},
            {'kind': 'DELIVERED', 'contextRef': 'company', 'subjectScope': {'selections': [
                primary('all'), {'batchId': 'benchmark', 'role': 'REFERENCE'}]}},
            {'kind': 'PENDING', 'contextRef': 'probe', 'subjectScope': {'selections': [primary('unsent')]}}]
        turn = SimpleNamespace(state={'request': '按板块口径对数据进行分析', 'businessContexts': history})
        self.assertEqual([primary('all')], regroup_subject(turn))
        turn.state['request'] = '回到前面二级单位的结果，按板块口径分析'
        self.assertEqual([], regroup_subject(turn))

    def test_a_grouped_reference_must_cover_the_population_being_regrouped(self):
        from analysis_extension.followup_scope import validate_regroup_references
        anchors = [{'captureRef':'last','batchId':'members'}]
        choice = {'role':'REFERENCE', 'captureRef':'earlier','stepId':'group','batchId':'groups'}
        capture = {'originalToolName':'execute_budget_query','request':{'groupBy':['分类']}}
        turn = SimpleNamespace(service=SimpleNamespace(owner='owner',store=SimpleNamespace(get_capture=lambda *args:capture)))
        with patch('analysis_extension.followup_scope._query',return_value={'aggregation':{'groupBy':['分类']}}), \
             patch('analysis_extension.followup_scope._inherited_tables',return_value=[(anchors[0],{}, {},None)]), \
             patch('analysis_extension.followup_scope._same_source',return_value=True), \
             patch('analysis_extension.followup_scope._grouped_selected_members',return_value=False) as covers, \
             patch('analysis_extension.source_views.register_selections',return_value=[{'sourceRef':'chosen'}]):
            with self.assertRaises(AnalysisError) as err:
                validate_regroup_references(turn,[choice],anchors)
            self.assertEqual(err.exception.details['candidates'],[{'kind':'MEMBERS','sourceRef':'chosen'}])
            self.assertTrue(covers.call_args.kwargs['entire_selection'])
            covers.return_value = True
            validate_regroup_references(turn,[choice],anchors)
            covers.reset_mock()
            validate_regroup_references(turn,[choice],[])
            validate_regroup_references(turn,[{**choice,'captureRef':'last'}],anchors)
            self.assertFalse(covers.called)

    def test_historical_plan_window_is_separate_from_the_current_business_rule(self):
        from analysis_extension.allocation_evidence import allocation_operand_window, previous_allocation_window
        state = {'request': '按2026年前11个月实际编规则版，比较与历史版的差额',
                 'businessContexts': [{'kind': 'PENDING', 'contextRef': 'earlier',
                     'request': '把2027年年度预算按2025年全年的实际月度占比拆到各月。'}]}
        historic = previous_allocation_window(state)
        self.assertEqual([f'2025Y{month:04}' for month in range(1,13)], historic['periods'])
        current = {'periods': [f'2026Y{month:04}' for month in range(1,12)], 'quote': '2026年前11个月'}
        inputs = lambda periods: [{'dimensions': {'MD_SCENE': 'ACTUAL', 'DATATIME': p}} for p in periods]
        for method, periods, expected in [('HISTORY_SHARE', historic['periods'], historic),
                                          ('HISTORY_SHARE', current['periods'], current),
                                          ('GUIDED', historic['periods'], current)]:
            with self.subTest(method=method, year=periods[0]):
                window = allocation_operand_window(state, {'method': method}, inputs(periods), current)
                self.assertEqual(expected['periods'], window['periods'])
        both = inputs(historic['periods'] + current['periods'])
        with self.assertRaises(AnalysisError) as ambiguous:
            allocation_operand_window(state, {'method': 'HISTORY_SHARE'}, both, current)
        self.assertCountEqual([historic['quote'], current['quote']], ambiguous.exception.details['choices'])
        for choice in (historic, current):
            spec = {'method': 'HISTORY_SHARE', 'historyPeriod': choice['quote']}
            self.assertEqual(choice['periods'], allocation_operand_window(state, spec, both, current)['periods'])
        with self.assertRaises(AnalysisError):
            allocation_operand_window(state, {'method': 'GUIDED', 'historyPeriod': historic['quote']}, both, current)
        from analysis_extension.task_projection import render
        hint = render({'allocationBasis': {'historyPeriod': current['quote'], 'verification': '',
                    'historicalComparison': {'historyPeriod': historic['quote'], 'next': '重建历史版'}}})
        for term in (historic['quote'], current['quote'], 'monthlyPlan.historyPeriod'):
            self.assertIn(term, hint)
        state['followupContext'] = {'mode': 'NEW'}
        self.assertIsNone(previous_allocation_window(state))

    def test_immediate_reference_and_named_older_population(self):
        records=[{'contextRef':'early','kind':'DELIVERED'},{'contextRef':'latest','kind':'DELIVERED'},
                 {'contextRef':'unfinished','kind':'PENDING'}]
        for question in ('这笔数据具体包括哪些费用？','这笔预计具体包括哪些费用？','按板块口径对数据进行分析'):
            self.assertEqual(immediate_result({'businessContexts':records,'request':question}),'latest')
        self.assertIsNone(immediate_result({'businessContexts':records,'request':'回看前面那组单位，按板块口径分析'}))

class ForecastProposalReconciliationTest(TestCase):
    def setUp(self):
        self.projection = {'asOf': '2026Y0009', 'unit': '元', 'value': '100.00',
                           'periods': ['2026Y0010', '2026Y0011', '2026Y0012'], 'filed': {}}

    def verify(self, rows):
        from analysis_extension.allocation_display import verify_report_tables
        html = '<table>' + ''.join('<tr>' + ''.join(f'<td>{v}</td>' for v in row) + '</tr>'
                                    for row in rows) + '</table>'
        verify_report_tables({}, html, forecast=self.projection)

    def test_alternative_weights_must_each_allocate_the_available_balance(self):
        from analysis_extension.models import AnalysisError
        rows = [['月份', '表内预计（元）', '建议一（元）', '建议二（元）'],
                ['10月', '空', '25.00', '33.33'], ['11月', '空', '25.00', '33.33'],
                ['12月', '空', '50.00', '33.33']]
        with self.assertRaises(AnalysisError) as error:
            self.verify(rows)
        self.assertEqual(error.exception.code, 'FORECAST_ALLOCATION_TOTAL_MISMATCH')
        self.assertEqual(error.exception.details['difference'], '0.01')
        rows[-1][-1] = '33.34'
        self.verify(rows)
        self.verify(list(zip(*rows)))

    def test_chat_excerpt_uses_actual_rounding_month_and_preserves_alternative_weights(self):
        from analysis_extension.allocation_display import forecast_excerpt
        rows = [['月份','建议（元）'],['10月','33.34'],['11月','33.33'],['12月','33.33']]
        with self.assertRaises(AnalysisError) as conflict:
            forecast_excerpt(self.projection,[('',rows)],'等额分摊为每月 33.33 元。')
        self.assertEqual(conflict.exception.code,'FORECAST_ALLOCATION_TEXT_MISMATCH')
        excerpt = forecast_excerpt(self.projection,[('',rows)],'各月约 33.33 元。')
        self.assertIn('10 月 33.34 元',excerpt)
        self.assertIn('12 月 33.33 元',excerpt)
        self.assertIn('合计 100.00 元',excerpt)

    def test_filed_forecast_is_removed_before_checking_unfilled_months(self):
        from analysis_extension.models import AnalysisError
        self.projection['filed'] = {'2026Y0010': '20'}
        rows = [['月份', '分月建议（元）'], ['11月', '36'], ['12月', '44']]
        self.verify(rows)
        rows[-1][-1] = '64'
        with self.assertRaises(AnalysisError) as error:
            self.verify(rows)
        self.assertEqual(error.exception.details['expected'], '80.00')

    def test_display_unit_and_currency_accuracy(self):
        from analysis_extension.models import AnalysisError
        self.projection.update(value='10000', unit='元')
        self.verify([['月份', '建议（万元）'], ['10月', '.35'], ['11月', '.45'], ['12月', '.20']])
        self.projection['value'] = '10000.01'
        self.verify([['月份', '建议（万元）'], ['10月', '.35万元'], ['11月', '.45万元'], ['12月', '.20万元']])
        with self.assertRaises(AnalysisError):
            self.verify([['月份', '建议（万元）'], ['10月', '.15'], ['11月', '.45'], ['12月', '.20']])

    def test_weights_other_years_and_subperiods_keep_their_own_basis(self):
        self.verify([['月份', '建议权重（%）'], ['10月', '1'], ['11月', '2'], ['12月', '3']])
        self.verify([['月份', '建议（元）'], ['2025年10月', '5'], ['2025年11月', '6'], ['2025年12月', '7']])
        self.verify([['月份', '建议（元）'], ['10月', '5'], ['11月', '6']])

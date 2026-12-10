from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from analysis_business_tables_test import fact
from analysis_presentation_fixtures import PresentationCase
from analysis_markdown_delivery_test import query_turn
from analysis_extension.direct_query_delivery import source_answer
from analysis_extension.models import AnalysisError
from analysis_extension.query_comparison import confirmed_coordinate_terms, make_plan, requests


class ComparisonDeclarationTest(PresentationCase):
    def test_review_uses_each_operands_selected_receipt_after_an_extra_read_fails(self):
        from analysis_extension.query_comparison import ComparisonSource, comparison_reads
        from analysis_extension.review_request import make_review_request

        def receipt(form, values):
            rows = [{'value': v, 'valueState': 'NO_DATA' if v is None else 'PRESENT'} for v in values]
            return {'status': 'SUCCEEDED', 'data': {'purpose': 'QUERY', 'complete': True,
                    'resultSets': [{'context': {'formName': form}, 'rows': rows}]}}

        plan = {'items': [{'id': i, 'terms': [i]} for i in ('甲表预算', '甲表实际', '乙表实际')]}
        zero, empty = receipt('甲表', ['0']), receipt('甲表', [None, None])
        selections = {label: ComparisonSource('same-receipt', {}, selected, frozenset({index}))
                      for index, (label, selected) in enumerate([('甲表预算', zero), ('甲表实际', empty)])}
        observations = comparison_reads(plan, selections)
        self.assertEqual([(r['status'], r.get('rowCount')) for r in observations],
                         [('已取得来源回执', 1), ('已查完，来源为空', 2), ('尚无已核实回执', None)])
        payload = {'userRequest': '比较两表的预算与实际', 'evidence': {'comparisonReads': observations,
                   'sources': [{'captureRef': 'retry', 'diagnostic': {'error': '查询失败'}}]}}
        material = make_review_request(payload, query=True).markdown
        self.assertIn('甲表实际 | 甲表 | 已查完，来源为空 | 2', material)
        self.assertIn('乙表实际 |  | 尚无已核实回执', material)
        self.assertIn('查询失败', material)

    def test_forecast_material_uses_the_member_and_form_already_bound_on_the_annual_cell(self):
        from analysis_extension.forecast_delivery import _source_metric
        target = {'formName':'经营费用', 'dimensions':{'FEE':'07','MD_ORG':'A'},
                  'dimensionNames':{'FEE':'服务费', 'MD_ORG':'甲'},
                  'conditionEvidence':[{'dimensionCode':'FEE','objectCode':'07'},{'dimensionCode':'MD_ORG','objectCode':'A'}]}
        self.assertEqual(_source_metric(target, '经营费用-服务费'), '服务费')
        self.assertEqual(_source_metric(target, '经营费用 服务费'), '服务费')
        self.assertEqual(_source_metric(target, '经营费用服务费'), '经营费用服务费')
        self.assertEqual(_source_metric(target, '经营费用-甲'), '经营费用-甲')
        self.assertEqual(_source_metric(target, '差旅费'), '差旅费')
        self.assertEqual(_source_metric({**target,'dimensions':{'FEE':'08'}}, '经营费用-服务费'), '经营费用-服务费')

    async def test_calculating_the_outstanding_period_reads_filed_forecasts_in_the_declared_scope(self):
        from analysis_extension import forecast_delivery

        def row(period, scene, value, unit='甲'):
            return {'ref': period + scene, 'bindingRef': 'task|form', 'sourceMeasureCode': 'amount', 'unit': '元',
                    'dimensions': {'DATATIME': period, 'MD_SCENE': scene, 'ORG': unit, 'FEE': 'service'},
                    'valueState': 'PRESENT' if value is not None else 'NO_DATA', 'value': value}

        annual = dict(row('2030N0001', 'FORECAST', '1200'), periodAggregation={'method': 'SUM', 'ruleSource': 'form/E3'})
        actual = [row(f'2030Y{month:04}', 'ACTUAL', '80') for month in range(1, 10)]
        operands = [('annual', [annual]), ('closed', actual)]
        question = '用全年预计和已结账的九个月实际，测算第四季度预计。'
        reader = AsyncMock()
        restricted = SimpleNamespace(state={'request': question, 'executionPolicy': {'sourceQueries': False}},
                                     service=SimpleNamespace(allocation_reader=reader))
        self.assertIsNone(await forecast_delivery._projection(restricted, operands, metric='服务费'))
        reader.assert_not_awaited()
        for wording in ('仅列全年预计和已结账实际', '不需要测算第四季度预计', '请算出10月预计'):
            with self.subTest(wording=wording), patch.object(forecast_delivery, '_read_forecast', new_callable=AsyncMock) as read:
                self.assertIsNone(await forecast_delivery._projection(SimpleNamespace(state={'request': wording}), operands))
                read.assert_not_awaited()

        for amounts, unit, expected in [([None, None, None], '甲', '480'), (['70','80','90'], '甲', '240'),
                                        ([], '甲', None), ([None, None], '甲', None), ([None]*3, '乙', None)]:
            rows = [row(f'2030Y{month:04}', 'FORECAST', value, unit) for month, value in enumerate(amounts, 10)]
            turn = SimpleNamespace(state={'request': question, 'queryIntent': {'metric':'经营费用-服务费'}})
            with self.subTest(amounts=amounts, unit=unit), patch.object(forecast_delivery, '_read_forecast',
                    new=AsyncMock(return_value=('filed', rows))) as read:
                result = await forecast_delivery._projection(turn, operands, metric='服务费')
                read.assert_awaited_once()
                self.assertEqual(read.await_args.args[3], '服务费')
                self.assertEqual(read.await_args.args[4], {'kind':'RANGE', 'start':{'type':'MONTH','year':2030,'period':10},
                                                          'end':{'type':'MONTH','year':2030,'period':12}})
                if expected is None:
                    self.assertIsNone(result)
                else:
                    self.assertEqual(result['value'], expected)
                    self.assertEqual(result['operandRefs'], ['annual', 'closed'])
                    self.assertEqual(result['sourceRefs'], ['annual', 'closed', 'filed'])

    def test_missing_declared_scene_retries_the_same_comparison_operands_once(self):
        from analysis_extension.query_comparison import _restore_shared_scene
        question = '对比两类服务费的预计值'
        turn = SimpleNamespace(state={'request':question})
        query = {'shared':['服务费'], 'items':[{'terms':['甲类']}, {'terms':['乙类']}]}
        plan = make_plan(turn, query, target_scene='预计数')
        ids, before = next(requests(plan))
        rejected = {'items':ids, 'refs':['failed-read'], 'draftRejected':True, 'needsCorrection':True,
                    'unassignedPhrases':['预计']}
        plan['runs'] = [rejected]
        for changes, wording in [
                ({}, '比较两类服务费的预计值和实际值'),
                ({'declaredScenario':'预算'}, question),
                ({'runs':[{**rejected,'unassignedPhrases':['预计','服务费']}]}, question),
                ({'items':[{**plan['items'][0],'scenario':'预计'},plan['items'][1]]}, question),
                ({'items':[{**plan['items'][0],'dimensions':{'本期情景':['预计']}},plan['items'][1]]}, question),
                ({'items':[{**plan['items'][0],'sourceRef':'prior-actual'},plan['items'][1]]}, question)]:
            with self.subTest(changes=changes, wording=wording):
                case = deepcopy({**plan, **changes})
                original = deepcopy(case)
                self.assertFalse(_restore_shared_scene(case, wording))
                self.assertEqual(case, original)
        self.assertTrue(_restore_shared_scene(plan, question))
        self.assertFalse(_restore_shared_scene(plan, question))
        new_ids, retried = next(requests(plan))
        self.assertEqual(new_ids, ids)
        before['intentDraft']['sharedConditions'].append({'text':'预计'})
        self.assertEqual(retried, before)
        self.assertEqual(plan['runs'], [{**rejected,'needsCorrection':False}])

    async def test_reclassifying_form_keeps_current_operands_and_reruns_with_corrected_scope(self):
        from analysis_extension.turn_completion import TurnCompletion
        question = '查看经营费用的服务费，给我全年预计、1—8月实际累计和剩余预计合计'
        self.service.turn = turn = TurnCompletion(self.service, {'request':question, 'turnKey':'scope-label'})
        annual = {'terms':['服务费'], 'scenario':'预计', 'periodText':'全年',
                  'periodRequest':{'kind':'PERIOD','start':{'type':'YEAR','year':2030}}}
        closed = {'terms':['服务费'], 'scenario':'实际', 'periodText':'1—8月',
                  'periodRequest':{'kind':'YEAR_TO_DATE','end':{'type':'MONTH','year':2030,'period':8}}}
        original = {'metric':'服务费','task':'经营费用'}
        execute = AsyncMock(return_value='等待取数')
        with patch('analysis_extension.query_comparison.execute', execute):
            await self.service.task(mode='DIRECT', intent=original, comparison={'items':[annual,closed],
                                    'calculationQuote':'剩余预计合计'})
            before = deepcopy(turn.state['comparisonPlan'])
            turn.state['comparisonPlan']['runs'] = [{'items':[before['items'][0]['id']], 'complete':False}]
            await self.service.task(mode='DIRECT',intent={'metric':'服务费','task':None,'form':'经营费用'})
            after = turn.state['comparisonPlan']
            self.assertEqual([before[k] for k in ('items','groups','calculationQuote','presentation')],
                             [after[k] for k in ('items','groups','calculationQuote','presentation')])
            self.assertNotEqual(before['revision'],after['revision'])
            self.assertFalse(after.get('runs'))
            self.assertEqual(turn.state['queryIntent']['form'],'经营费用')
            self.assertFalse(turn.state['queryIntent'].get('task'))
            self.assertEqual(execute.await_count,2)
            await self.service.task(mode='DIRECT',intent={'metric':'差旅费'},context={'mode':'NEW'})
            self.assertNotIn('comparisonPlan',turn.state)


class ComparisonTests(TestCase):
    def test_closing_can_bind_an_untyped_quarter_separately_from_its_year(self):
        question = '假设结账到2030年9月末。查服务费全年预计、1—9月实际累计和剩余四季度的预计合计。'
        declaration = {'items':[
            {'terms':['服务费'], 'scenario':'全年预计', 'periodText':'全年',
             'periodRequest':{'kind':'PERIOD','start':{'type':'YEAR','year':2030}}},
            {'terms':['服务费'], 'scenario':'四季度预计', 'periodText':'2030年四季度'}]}
        turn = SimpleNamespace(state={'request':question})
        item = make_plan(turn, declaration)['items'][-1]
        self.assertEqual(item['periodRequest'], {'kind':'PERIOD','start':{'type':'QUARTER','year':2030,'period':4}})
        self.assertEqual((item['periodText'],item['scenario']), ('四季度','预计数'))
        for other in (question.replace('四季度', '三季度'), question+'另看2029年。'):
            with self.subTest(other=other), self.assertRaises(AnalysisError):
                make_plan(SimpleNamespace(state={'request':other}), declaration)

    def test_monthly_cutoff_and_quarter_use_the_declared_numbers_and_source_periods(self):
        from analysis_extension.budget_period_selection import reconcile_period_bounds
        text = '结账到2032年6月底。看全年预计、1—6月实际累计和三季度预计。'
        year = {'type':'YEAR','year':2032}
        by_month = {'type':'MONTH','year':2032}
        ytd = {'kind':'YEAR_TO_DATE','end':{**year,'period':6}}
        quarter = {'kind':'PERIOD','start':{**by_month,'period':7},'end':{**by_month,'period':9}}
        self.assertEqual(reconcile_period_bounds(ytd,'1—6月',text),{'kind':'YEAR_TO_DATE','end':{**by_month,'period':6}})
        self.assertEqual(reconcile_period_bounds(quarter,'2032年第三季度',text),
                         {'kind':'PERIOD','start':{'type':'QUARTER','year':2032,'period':3}})
        self.assertEqual(reconcile_period_bounds({'kind':'PERIOD','start':year,'end':year},'全年',text),
                         {'kind':'PERIOD','start':year})
        short = {**quarter,'end':{**by_month,'period':8}}
        for period, caption, wording in [(ytd,'1—5月',text),(ytd,'2—6月',text),
                                        (ytd,'1—6月',text+'还要看2031年。'),(short,'三季度',text)]:
            with self.subTest(period=period,caption=caption,wording=wording):
                self.assertEqual(reconcile_period_bounds(period,caption,wording), period)

    def test_shared_calendar_year_keeps_only_proven_target_periods(self):
        from analysis_extension.budget_period_selection import detached_calendar_quote
        year = 2031
        ytd = {'kind':'YEAR_TO_DATE','end':{'type':'MONTH','year':year,'period':6}}
        quarter = {'kind':'PERIOD','start':{'type':'QUARTER','year':year,'period':3}}
        question = '到2031年6月底，给我1—6月实际和三季度预计。'
        self.assertEqual(detached_calendar_quote('2031年1—6月',ytd,question),'1—6月')
        self.assertEqual(detached_calendar_quote('2031年第三季度',quarter,question),'三季度')
        month = {'kind':'PERIOD','start':{'type':'MONTH','year':year,'period':11}}
        self.assertEqual(detached_calendar_quote('2031年11月',month,'查2031年9月和11 月。'), '11 月')
        for words in ('查2031年9至11月。','查2031年9月和2030年11月。','查2031年截至11月底的数据。'):
            self.assertIsNone(detached_calendar_quote('2031年11月',month,words))
        for caption, selection, words in [('2030年1—6月',ytd,question),
                                          ('2031年5—6月',ytd,question),
                                          ('2031年第三季度',quarter,question+'还要看2030年。'),
                                          ('2031年第三季度',quarter,'查2031年二季度。')]:
            with self.subTest(caption=caption,words=words):
                self.assertIsNone(detached_calendar_quote(caption,selection,words))

    def test_closing_calculation_binds_monthly_actuals_but_respects_a_named_cumulative_scene(self):
        annual = {'kind':'PERIOD', 'start':{'type':'YEAR','year':2031}}
        closed = {'kind':'YEAR_TO_DATE', 'end':{'type':'MONTH','year':2031,'period':6}}
        question = '到六月末，查全年预计、1—6月实际累计，给我剩余月份预计。'
        items = [{'terms':['服务费'],'scenario':'全年预计','periodText':'全年预计','periodRequest':annual},
                 {'terms':['服务费'],'scenario':'实际累计','periodText':'1—6月','periodRequest':closed}]
        declaration = {'items':items,'calculationQuote':'剩余月份预计'}
        def plan(request):
            return make_plan(SimpleNamespace(state={'request':request}),declaration)
        standard = plan(question)
        self.assertEqual([(i['periodText'],i['scenario']) for i in standard['items']],
                         [('全年','预计数'),('1—6月','实际数')])
        self.assertEqual(standard['presentation']['periodAggregation'],'1—6月实际累计')
        for extra in ('按“实际累计”情景单独取数。','第二项直接读实际累计单元格。'):
            with self.subTest(extra=extra):
                named = plan(question + extra)
                self.assertEqual(named['items'][1]['scenario'],'实际累计')
                self.assertNotIn('periodAggregation',named.get('presentation',{}))
        named_annual = plan(question+'第一项按“全年预计”情景查询。')
        self.assertEqual(named_annual['items'][0]['scenario'],'全年预计')
        relation = {'items': items, 'relationQuote':'查全年预计、1—6月实际累计，给我剩余月份预计'}
        related = make_plan(SimpleNamespace(state={'request':question}),relation)
        self.assertEqual(related['items'][1]['scenario'],'实际数')
        self.assertFalse(related.get('calculationQuote'))
        named = make_plan(SimpleNamespace(state={'request':question+'第二项取“实际累计”情景。'}),relation)
        self.assertEqual(named['items'][1]['scenario'],'实际累计')
        relation = deepcopy(relation)
        relation['items'][1]['periodRequest'] = {'kind':'YEAR_TO_DATE','end':{'type':'YEAR','year':2031,'period':6}}
        corrected = make_plan(SimpleNamespace(state={'request':'2031年，'+question}),relation)
        self.assertEqual((corrected['items'][1]['scenario'],corrected['items'][1]['periodRequest']),('实际数',closed))

    def test_qualified_operand_uses_separately_declared_member_and_period(self):
        question = '查经营费中的服务费，给我全年预计和1—9月实际累计，以及剩余四季度的预计合计。'
        base = {'shared':['经营费','服务费'], 'calculationQuote':'剩余四季度的预计合计', 'items':[
            {'terms':['经营费 服务费'], 'periodText':'全年', 'scenario':'全年预计', 'scenarioQuote':'全年预计',
             'periodRequest':{'kind':'PERIOD','start':{'type':'YEAR','year':2030}}},
            {'terms':['经营费 服务费'], 'periodText':'1—9月', 'scenario':'实际',
             'periodRequest':{'kind':'RANGE','start':{'type':'MONTH','year':2030,'period':1},
                              'end':{'type':'MONTH','year':2030,'period':9}}}]}
        plan = make_plan(SimpleNamespace(state={'request':question}),base,target_metric='服务费')
        self.assertEqual([(i['terms'],i['scenario']) for i in plan['items']], [(['服务费'],'预计数'),(['服务费'],'实际')])
        self.assertEqual(plan['presentation'], {'statistics':'合计','periodAggregation':'1—9月实际累计'})
        special = question + '使用“全年预计”情景，科目全名为“经营费 服务费”。'
        named = make_plan(SimpleNamespace(state={'request':special}),base,target_metric='服务费')
        self.assertEqual(named['items'][0]['scenario'],'全年预计')
        self.assertEqual(named['items'][0]['terms'],['经营费 服务费'])

    def test_an_inherited_structured_year_supplies_evidence_for_a_repeat_query(self):
        from analysis_extension.followup_scope import _inherit_confirmed_period
        annual = {'kind':'PERIOD','start':{'type':'YEAR','year':2031}}
        previous = {'scope':{'periodRequest':annual}, 'intentDraft':{'targets':[{'id':'one'}]}}
        request = {'intentDraft':{'targets':[{'id':'new'}]}}
        self.assertEqual(_inherit_confirmed_period(request,[previous]), '2031年')
        self.assertEqual(request['intentDraft']['targets'][0]['periodText'],'2031年')
        other = {'scope':{'periodRequest':{'kind':'PERIOD','start':{'type':'YEAR','year':2030}}}}
        self.assertIsNone(_inherit_confirmed_period({'intentDraft':{'targets':[]}},[previous,other]))

    def test_outstanding_forecast_in_declared_calculation_is_distinct_from_a_lookup(self):
        from analysis_extension.forecast_delivery import _closing_months
        months = {10,11,12}
        self.assertIsNone(_closing_months('剩余四季度的预计合计', months))
        for caption, expected in [('剩余四季度的预计合计',months),('第四季度的预计',months),('三季度的预计合计',{7,8,9})]:
            with self.subTest(caption=caption):
                self.assertEqual(_closing_months('列出全年金额和' + caption, months, calculation_quote=caption), expected)
                self.assertIsNone(_closing_months('不用' + caption, months, calculation_quote=caption))
                self.assertIsNone(_closing_months('只查全年金额', months, calculation_quote=caption))

    def test_calendar_and_scenario_attached_to_aggregates_keep_separate_evidence(self):
        question = '查服务费的全年预计、1—8月实际累计和第四季度的预计合计。'
        items = [{'periodText': '全年预计', 'scenario':'预计数', 'periodRequest':{'kind':'PERIOD','start':{'type':'YEAR','year':2028}}},
                 {'periodText':'1—8月实际累计', 'scenario':'实际数', 'periodRequest':{'kind':'YEAR_TO_DATE','end':{'type':'MONTH','year':2028,'period':8}}},
                 {'periodText':'第四季度的预计', 'scenario':'预计数', 'periodRequest':{'kind':'PERIOD','start':{'type':'QUARTER','year':2028,'period':4}}}]
        plan = make_plan(SimpleNamespace(state={'request':question}),{'items':[dict(i, terms=['服务费']) for i in items]})
        self.assertEqual([i['periodText'] for i in plan['items']], ['全年','1—8月','第四季度'])
        for _, request in requests(plan):
            self.assertEqual(request['intentDraft']['presentation'], {'statistics':'合计','periodAggregation':'1—8月实际累计'})
        # The source reads may be just the annual forecast and the closed months.
        # The computed open-period total is still a presentation request.
        operands = [dict(i, terms=['服务费']) for i in items[:2]]
        for suffix, expected in [('预计合计', True), ('预计合计科目', False)]:
            quoted = '全年预计、1—8月实际累计和第四季度的' + suffix
            derived = make_plan(SimpleNamespace(state={'request':'查服务费的'+quoted+'。'}),
                                {'items':operands, 'calculationQuote':quoted})
            self.assertEqual(derived['presentation'].get('statistics'), '合计' if expected else None)
            self.assertEqual(derived['presentation']['periodAggregation'], '1—8月实际累计')
        # A stored scene with the same label must be selected independently.
        items[1]['scenario'] = '实际累计'
        plan = make_plan(SimpleNamespace(state={'request':question}), {'items':[dict(i,terms=['服务费']) for i in items]})
        self.assertNotIn('periodAggregation',plan['presentation'])


    def test_annual_operand_and_monthly_series_keep_their_own_grains(self):
        from analysis_extension.query_comparison import apply_item_intent
        annual = {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': 2028}}
        through_march = {'kind': 'RANGE', 'start': {'type': 'MONTH', 'year': 2028, 'period': 1},
                         'end': {'type': 'MONTH', 'year': 2028, 'period': 3}}
        question = '研发中心服务费全年预计完成多少？将全年预计减去一至三月的实际发生额，列出每月实际。'
        state = {'request': question, 'queryIntent': {'grouping': '按月'}}
        inputs = {'shared': ['研发中心'], 'items': [
            {'terms': ['服务费'], 'periodRequest': annual, 'scenario': '预计'},
            {'terms': ['服务费'], 'periodRequest': through_march, 'scenario': '实际'}]}
        plan = state['comparisonPlan'] = make_plan(SimpleNamespace(state=state), inputs)
        self.assertEqual([item.get('annualValueYear') for item in plan['items']], [2028, None])
        for grouping, expected in [([], [[], None]), (['月份', '机构'], [['机构'], ['月份', '机构']])]:
            with self.subTest(grouping=grouping):
                plan['groupBy'] = grouping
                lookups = [r for _, r in requests(plan)]
                for r in lookups:
                    apply_item_intent(state, r)
                self.assertEqual([r.get('groupBy') for r in lookups], expected)
                self.assertEqual([r['scope']['periodRequest'] for r in lookups], [annual, through_march])
        state['request'] = '把两年的服务费预算按月对比。'
        inputs['items'][1] = {'terms': ['服务费'], 'scenario': '预算',
                              'periodRequest': {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': 2027}}}
        plan = make_plan(SimpleNamespace(state=state), inputs)
        self.assertFalse(any(item.get('annualValueYear') for item in plan['items']))
        self.assertEqual([r['groupBy'] for _, r in requests(plan)], [['月份'], ['月份']])

    def test_annual_comparison_accepts_the_selected_annual_observation_including_a_confirmed_empty(self):
        from analysis_extension.query_comparison import ComparisonSource, missing_annual_operands
        item = {'id': 'fee', 'terms': ['服务费'], 'annualValueYear': 2028, 'scenario': '预计'}
        turn = SimpleNamespace(state={'comparisonPlan': {'items': [item], 'shared': ['研发中心', '费用表']}})
        annual = {'dataPeriod': '2028N0001', 'valueState': 'PRESENT', 'value': '15.00', 'captureRef': 'annual',
                  'formName': '费用表', 'dimensionNames': {'MD_SCENE':'预计数','MD_ORG':'研发中心','FEE':'服务费'}}
        month = {**annual, 'dataPeriod': '2028Y0001', 'valueState': 'NO_DATA', 'value': None, 'captureRef': 'monthly'}
        with patch('analysis_extension.query_comparison.matching_sources', return_value={}):
            for wrong in (month, {**annual, 'dimensionNames': {**annual['dimensionNames'], 'MD_SCENE':'预算数'}},
                          {**annual, 'dimensionNames': {**annual['dimensionNames'], 'MD_ORG':'销售中心'}},
                          {**annual, 'dataPeriod': '2027N0001'}):
                self.assertEqual([i['targetId'] for i in missing_annual_operands(turn, {'facts': [wrong]})], ['fee'])
            for state in ('PRESENT','NO_DATA','NULL'):
                self.assertEqual(missing_annual_operands(turn, {'facts': [{**annual, 'valueState': state}]}), [])
        native = {'data': {'resultSets': [{'context': {'formName': '费用表'}, 'rows': [month]}]}}
        selected = ComparisonSource('monthly', native, native, frozenset({0}))
        with patch('analysis_extension.query_comparison.matching_sources', return_value={'fee': selected}):
            self.assertEqual(missing_annual_operands(turn, {'facts': [month]}), [])
            self.assertTrue(missing_annual_operands(turn, {'captureRefs':['monthly'], 'facts': [{**month, 'captureRef': 'unrelated'}]}))
            self.assertTrue(missing_annual_operands(turn, {'facts': [{**month, 'dataPeriod': '2028Y0002'}]}))

    def test_calendar_grouped_empty_rows_cannot_prove_the_native_annual_value(self):
        from analysis_extension.query_comparison import matching_sources
        turn, _ = query_turn([])
        item = {'id':'y', 'terms':['经费'], 'scenario':'预计', 'annualValueYear':2030}
        plan = {'items':[item], 'runs':[{'items':['y'], 'refs':['c']}]}
        capture = turn.service.store.get_capture(None, 'c')
        capture.update(turnKey='current')
        capture['request']['groupBy'] = ['月份']
        source = capture['response']['data']
        source['targets'][0]['logicalTargetId'] = 'y'
        source['resultSets'][0]['rows'] = [fact('x',{'DATATIME':'2030Y0001'},None,valueState='NO_DATA')]
        turn.state.update(turnKey='current',comparisonPlan=plan)
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', side_effect=lambda c:c['response']):
            self.assertFalse(matching_sources(turn, plan))
            capture['request']['groupBy'] = []
            self.assertIn('y', matching_sources(turn, plan))
            capture['request']['groupBy'] = ['月份']
            source['resultSets'][0]['rows'][0]['dimensions']['DATATIME'] = '2030N0001'
            self.assertIn('y', matching_sources(turn, plan))

    def test_two_expenses_use_the_shared_declared_scenario_and_preserve_named_measures(self):
        from analysis_extension.query_comparison import apply_item_intent
        state = {'request': '交通费和餐费的实际支出分别多少？', 'queryIntent': {'scenario':'实际数'}}
        declaration = {'shared':['实际支出'], 'items':[{'terms':['交通费']}, {'terms':['餐费']}]}
        for metric, declared, expected in [(None,'实际数','实际'), ('实际支出','实际数','实际支出'),
                                           (None,'预算','实际支出')]:
            with self.subTest(metric=metric,scenario=declared):
                state['queryIntent'] = {'scenario':declared, 'metric':metric}
                plan = state['comparisonPlan'] = make_plan(SimpleNamespace(state=state),declaration)
                _, req = next(requests(plan))
                apply_item_intent(state,req)
                self.assertEqual([p['text'] for p in req['intentDraft']['sharedConditions']], [expected])
                self.assertEqual([t['businessPhrases'][0]['text'] for t in req['intentDraft']['targets']], ['交通费','餐费'])

    def test_table_source_references_cover_a_shared_context_only_when_all_tables_match(self):
        import asyncio
        from unittest.mock import AsyncMock
        from analysis_extension.service import AnalysisService
        question = '将刚才的两项经费再作对比'
        host = SimpleNamespace(authorize=AsyncMock(),turn=SimpleNamespace(state={'request':question}))
        items = [{'sourceRef':r,'contextRef':'both','mention':label} for r,label in [('a','甲表·经费'),('b','乙表·经费')]]
        declaration = {'action':'declare','mode':'DIRECT','comparison':{'items':items},
                       'references':[{'use':'FACTS','mention':'刚才的两项','contextRef':'both'}]}
        directory = {'total':2,'sources':[{'sourceRef':'a'},{'sourceRef':'b'}]}
        with patch('analysis_extension.source_views.directory',return_value=directory), patch(
                'analysis_extension.query_comparison.make_plan',side_effect=RuntimeError('checked')) as compile_plan:
            with self.assertRaisesRegex(RuntimeError,'checked'):
                asyncio.run(AnalysisService.task(host,**deepcopy(declaration)))
            normalized = compile_plan.call_args.args[1]['items']
            self.assertEqual([(i['sourceRef'],i['mention']) for i in normalized],[('a','刚才的两项'),('b','刚才的两项')])
            directory['total'] = 3
            with self.assertRaises(AnalysisError) as caught:
                asyncio.run(AnalysisService.task(host,**deepcopy(declaration)))
            self.assertEqual(caught.exception.code,'INVALID_COMPARISON')

    def test_standard_scenario_captions_retain_the_same_scope_and_distinct_scenarios_release_it(self):
        from analysis_extension.scope_changes import intent_context, merge_intent
        for prior, proposed, retained in [
                ('预计','预计数',True),('预计完成','FORECAST',True),('实际数','实际',True),('BUDGET','预算值',True),
                ('预算','实际数',False),('实际数','预计数',False),('预计数',None,False),
                ('内部调整','内部调整数',False)]:
            with self.subTest(prior=prior, proposed=proposed):
                state={'request':'再按本轮明确的情景查同一业务表。','previousQueryIntent':{'scenario':prior}}
                patch={'scenario':proposed}
                context=intent_context(state,{'mode':'CONTINUE'},patch)
                effective=merge_intent(state,context,patch)
                self.assertEqual('scenario' not in context['changedFields'],retained)
                self.assertEqual(effective.get('scenario'),proposed)
                self.assertEqual(state['intentDecisions']['scenario']['operation'],'CLEAR' if proposed is None else 'INHERIT' if retained else 'SET')

    def test_member_reference_is_used_by_an_explicit_changed_comparison_operand(self):
        import asyncio
        from unittest.mock import AsyncMock
        from analysis_extension.service import AnalysisService
        question = '把刚才这笔数据与乙单位的同一项比较'
        host = SimpleNamespace(authorize=AsyncMock(),turn=SimpleNamespace(state={'request':question}))
        reference = {'use':'MEMBERS','mention':'刚才这笔数据','sourceRef':'prior'}
        items = [{'sourceRef':'prior','mention':'上次的值'},{'sameAs':1,'dimensions':{'机构':['乙单位']}}]
        declaration = {'action':'declare','mode':'DIRECT','references':[reference],'comparison':{'items':items}}
        with patch('analysis_extension.query_comparison.make_plan',side_effect=RuntimeError('compiled')) as compiler:
            with self.assertRaisesRegex(RuntimeError,'compiled'):
                asyncio.run(AnalysisService.task(host,**deepcopy(declaration)))
            self.assertEqual(compiler.call_args.args[1]['items'][0]['mention'],'刚才这笔数据')
            items[1] = {'terms':['另一项费用']}
            with self.assertRaises(AnalysisError) as caught:
                asyncio.run(AnalysisService.task(host,**deepcopy(declaration)))
            self.assertEqual(caught.exception.code,'INVALID_COMPARISON')

    def test_one_period_declared_for_two_measures_is_bound_to_both_native_targets(self):
        from analysis_extension.query_comparison import apply_item_intent
        month = '2028年3月'
        state = {'queryIntent':{'period':month}, 'request':f'查看{month}的租金与办公费。'}
        def read_request(question, first=None):
            st = {**state,'request':question}
            turn = SimpleNamespace(state=st)
            st['comparisonPlan'] = make_plan(turn,{'items':[{'terms':['租金'],**(first or {})},{'terms':['办公费']}]})
            _, req = next(requests(st['comparisonPlan']))
            apply_item_intent(st,req)
            return req
        req = read_request(state['request'])
        self.assertEqual(req['scope']['periodRequest'],{'kind':'PERIOD','start':{'type':'MONTH','year':2028,'period':3}})
        self.assertEqual([t['periodText'] for t in req['intentDraft']['targets']],[month,month])
        for question in ('比较租金和办公费。',f'截至{month}的累计支出是多少？',f'看{month}的租金和4月的办公费。'):
            with self.subTest(question=question):
                self.assertNotIn('periodRequest',read_request(question)['scope'])

    def test_unit_operands_use_separate_reads_and_metrics_with_one_unit_share_its_selector(self):
        plan = make_plan(None, {'items':[
            {'terms':['租金'], 'dimensions':{'机构':['东区'],'组织机构':['东区']}},
            {'terms':['服务费'], 'dimensions':{'组织机构':['东区']}},
            {'terms':['租金'], 'dimensions':{'机构':['西区']}}]})
        (east, first), (west, second) = list(requests(plan))
        self.assertEqual(east, [i['id'] for i in plan['items'][:2]])
        self.assertEqual(west, [plan['items'][2]['id']])
        for ids, req, unit in ((east,first,'东区'),(west,second,'西区')):
            selector, = req['intentDraft']['dimensionScopes']
            self.assertEqual(selector['targetIds'],ids)
            self.assertEqual(selector['selector'],{'type':'VALUES','members':[unit]})
        self.assertEqual(plan['groups'],[east+west])

    def test_comparing_another_unit_keeps_the_member_selected_from_the_original_form(self):
        from analysis_extension.query_comparison import apply_item_intent

        state = {
            'request': '与另一家单位同一张表的这项费用比较',
            'previousQueryIntent': {'metric': '租金', 'population': '北区'},
            'queryIntent': {'metric': '费用表 租金', 'population': '南区'},
            'followupContext': {'mode': 'CONTINUE', 'changedFields': ['metric', 'population']},
        }
        previous = {'terms': ['租金'], 'coordinateSourceRef': 'selected', 'form': '费用表'}
        other = {'terms': ['维护费'], 'form': '费用表'}
        def intent(items):
            current = deepcopy(state)
            current['comparisonPlan'] = {'items': [dict(item, id=str(n)) for n,item in enumerate(items)]}
            apply_item_intent(current, {'intentDraft': {'targets': [{'id': str(n)} for n in range(len(items))]}})
            return current['queryIntent'], current['followupContext']['changedFields']

        actual, changes = intent([previous])
        self.assertEqual(actual['metric'], '租金')
        self.assertEqual(actual['population'], '南区')
        self.assertIn('population', changes)
        self.assertNotIn('metric', changes)
        for items in ([other], [previous, other], [{**other, 'coordinateSourceRef': 'second'}],
                      [{'terms': ['租金'], 'form': '另一张表'}]):
            with self.subTest(items=items):
                self.assertIn('metric', intent(items)[1])

    def test_explicit_pair_can_reuse_the_form_and_member_when_only_its_year_or_scenario_changes(self):
        from analysis_extension.query_comparison import _bind_named_counterparts
        receipt = {'rows':[{'dimensionNames':{'MD_ORG':'东区'}}], 'context':{'formName':'费用预算','taskName':'年度'},
                   'resolvedTerms':[{'term':'租金','dimensionCode':'cost'}]}
        fresh = {'terms':['租金','费用预算'],'scenario':'实际数'}
        turn = SimpleNamespace(state={'scopeEdits':[{'dimensionHint':'机构','selector':{'type':'VALUES','members':['东区']}}]})
        def pair(conditions, terms=fresh, groups=((1,2),)):
            items = [{'sourceRef':'previous'}, deepcopy(terms)]
            _bind_named_counterparts(turn,items,groups,conditions)
            return items[1]
        with patch('analysis_extension.query_comparison._source_result',return_value=({}, {}, receipt)), patch(
                'analysis_extension.adapters.budget_v2.receipt_from_capture',return_value={}), patch(
                'analysis_extension.query_lineage.selected_business_rows',return_value=[(receipt,receipt['rows'])]), patch(
                'analysis_extension.query_comparison._requery_conditions',return_value={'coordinateSourceRef':'previous'}) as locate:
            self.assertEqual(pair(['东区'])['coordinateSourceRef'],'previous')
            self.assertEqual(locate.call_args.args[2]['dimensions'], {'机构':['东区']})
            qualified = {**fresh,'terms':[*fresh['terms'],'实际数']}
            self.assertEqual(pair(['东区'],qualified)['coordinateSourceRef'],'previous')
            self.assertEqual(locate.call_args.args[2]['scenario'],'实际数')
            self.assertNotIn('coordinateSourceRef',pair(['东区'],{**fresh,'terms':[*fresh['terms'],'预计数']}))
            self.assertNotIn('coordinateSourceRef',pair(['东区'],{**fresh,'terms':['费用预算','实际数']}))
            self.assertNotIn('coordinateSourceRef',pair(['新区']))
            self.assertNotIn('coordinateSourceRef',pair(['东区'],{**fresh,'terms':['租金','销售表']}))
            self.assertNotIn('coordinateSourceRef',pair(['东区'],{**fresh,'terms':['办公费','费用预算']}))
            self.assertNotIn('coordinateSourceRef',pair(['东区'],groups=()))
            self.assertEqual(locate.call_count,2)

    def test_repeating_a_previous_values_business_coordinates_keeps_its_fact_reference(self):
        period = {'kind':'PERIOD','start':{'type':'YEAR','year':2028}}
        cap = {'request':{'scope':{'periodRequest':period}}}
        selected = {'rowCount':1,'selection':{'captureRef':'cap','resultSetId':'r'}}
        store = SimpleNamespace(get_capture=lambda *_:cap, get_source_view=lambda *_:selected)
        turn = SimpleNamespace(state={'request':'接着查同一机构、同一期间的服务费实际数'}, service=SimpleNamespace(owner='o',store=store))
        row = {'dataPeriod':'2028N0001','valueState':'PRESENT','value':'55.00',
               'dimensions':{'MD_ORG':'EAST','MD_SCENE':'ACTUAL','DATATIME':'2028N0001','FEE':'A'},
               'dimensionNames':{'MD_ORG':'东区','MD_SCENE':'实际数','FEE':'租金'}}
        result = {'resultSetId':'r','context':{'formName':'费用表','taskName':'预算任务'},
                  'resolvedTerms':[{'term':'租金','dimensionCode':'FEE'},{'term':'东区','dimensionCode':'MD_ORG'}],
                  'rows':[row]}
        receipt = {'status':'SUCCEEDED','data':{'resultSets':[result]}}
        item = {'sourceRef':'existing','terms':['租金'],'periodRequest':period,'periodText':'2028年',
                'scenario':'实际数','dimensions':{'组织机构':['东区']}}
        def plan(overrides):
            return make_plan(turn, {'items':[{**item,**overrides},{'terms':['服务费']}]})
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture',return_value=receipt), patch(
                'analysis_extension.history_references.bind',return_value=[{'sourceRef':'existing','contextRef':'old'}]):
            for state in ('PRESENT','NO_DATA','NULL'):
                row['valueState'] = state
                lookups = list(requests(plan({})))
                self.assertEqual(lookups[0][1]['basis'],{'kind':'FACTS','sourceRef':'existing'})
                self.assertEqual(lookups[1][1]['intentDraft']['targets'][0]['businessPhrases'],[{'text':'服务费'}])
            for new in ({'dimensions':{'组织机构':['西区']}},{'scenario':'预算数'},
                        {'periodRequest':{'kind':'PERIOD','start':{'type':'MONTH','year':2028,'period':1}}},
                        {'periodRequest':{'kind':'PERIOD','start':{'type':'YEAR','year':2029}}}):
                with self.subTest(new=new):
                    self.assertNotEqual(list(requests(plan(new)))[0][1]['basis']['kind'],'FACTS')
            with self.assertRaisesRegex(AnalysisError, '指标与所选来源不符'):
                plan({'terms':['业务招待费']})

    def test_confirmed_scope_member_only_replaces_a_repeated_free_text_filter_for_all_targets(self):
        from analysis_extension.query_comparison import remove_repeated_member_conditions
        from analysis_extension.scope_changes import apply_query_scopes
        def case(scopes):
            request = {'intentDraft':{'targets':[{'id':'one'},{'id':'two'}],
                       'sharedConditions':[{'text':term} for term in ('东区','旧单位','物业费')],
                       'dimensionScopes':scopes}}
            return request
        for group in ([], ['one','two'], ['one']):
            query = case([{'dimensionHint':'组织机构','targetIds':group,'selector':{'type':'VALUES','members':['东区']}}])
            remove_repeated_member_conditions(query)
            self.assertEqual('东区' in [p['text'] for p in query['intentDraft']['sharedConditions']], group==['one'])
        query = case([])
        apply_query_scopes({'scopeEdits':[{'dimensionHint':'组织机构','selector':{'type':'VALUES','members':['东区']}}]},query)
        remove_repeated_member_conditions(query)
        self.assertEqual(query['intentDraft']['sharedConditions'], [{'text':'旧单位'},{'text':'物业费'}])
        self.assertEqual(query['intentDraft']['dimensionScopes'][0]['selector']['members'],['东区'])

    def test_common_typed_month_and_members_are_emitted_only_at_their_coordinate(self):
        from analysis_extension.budget_period_selection import remove_repeated_period_condition
        turn = SimpleNamespace(state={'request':'看东区2028年5月两项费用的实际数'})
        period = {'kind':'PERIOD','start':{'type':'MONTH','year':2028,'period':5}}
        declaration = {'shared':['东区','2028年5月','实际'], 'items':[
            {'terms':[name], 'dimensions':{'组织机构':['东区']}, 'periodText':'2028年5月',
             'periodRequest':period} for name in ('租金','水费')]}
        _, request = next(requests(make_plan(turn, declaration)))
        self.assertEqual(request['intentDraft']['sharedConditions'], [{'text':'实际'}])
        self.assertEqual(request['scope']['periodRequest'], period)
        implicit = deepcopy(declaration)
        for item in implicit['items']:
            item.pop('periodText')
            item['mention'] = item['terms'][0]
        named_turn = SimpleNamespace(state={'request': '看东区2028年5月租金、水费的实际数'})
        _, from_shared = next(requests(make_plan(named_turn, implicit)))
        self.assertEqual([t['periodText'] for t in from_shared['intentDraft']['targets']], ['2028年5月'] * 2)
        self.assertEqual(from_shared['intentDraft']['sharedConditions'], [{'text': '实际'}])
        request['question'] = '比较东区2028年5月和2028年6月，另看截至2028年7月累计'
        request['intentDraft']['sharedConditions'] += [{'text':m} for m in ('2028年5月','2028年6月','2028年7月')]
        remove_repeated_period_condition(request)
        self.assertEqual([c['text'] for c in request['intentDraft']['sharedConditions']], ['实际','2028年6月','2028年7月'])
        request['scope']['periodRequest']['start']['period'] = 7
        remove_repeated_period_condition(request)
        self.assertIn({'text':'2028年7月'}, request['intentDraft']['sharedConditions'])

    def test_repaired_lookup_requires_the_same_form_member_period_and_scene(self):
        from analysis_extension.query_comparison import _replacement_targets
        month = {'kind':'PERIOD','start':{'type':'MONTH','year':2028,'period':5}}
        def selector(ident, targets):
            return {'id':ident, 'targetIds':targets, 'dimensionHint':'机构','selector':{'type':'VALUES','members':['东区']}}
        original = {'question':'东区费用表2028年5月两项实际数', 'scope':{'periodRequest':month,'formNames':['费用表']},
            'intentDraft':{'targets':[{'id':i, 'periodText':'2028年5月','businessPhrases':[{'text':i}]} for i in ('租金','水费')],
                'sharedConditions':[{'text':i} for i in ('东区','费用表','2028年5月','实际')],
                'dimensionScopes':[selector(i,[i]) for i in ('租金','水费')]}}
        corrected = deepcopy(original)
        corrected['scope'].pop('formNames')
        corrected['scope']['bindings'] = [{'text':'费用表','modelCode':'BUDGET_FORM_TEMPLATE','candidateId':'urn:source/BUDGET_FORM_TEMPLATE/F'}]
        corrected['intentDraft']['sharedConditions'] = [{'text':'实际'},{'text':'费用表'}]
        corrected['intentDraft']['dimensionScopes'] = [selector('common',[])]
        for i,target in enumerate(corrected['intentDraft']['targets']):
            target['id'] = str(i)
        data = {'origins':[{'originId':'read','formCode':'F'}],
                'resultSets':[{'context':{'formName':'费用表'}, 'rows':[{'valueState':state,'originRefs':['read']}]} for state in ('PRESENT','NO_DATA')]}
        self.assertEqual(_replacement_targets(original, corrected, data), {'0':'租金','1':'水费'})
        for path, value in [(('scope','periodRequest','start','period'),6),
            (('intentDraft','dimensionScopes',0,'selector','members'),['西区']),
            (('intentDraft','dimensionScopes',0,'targetIds'),['0']),
            (('intentDraft','sharedConditions',0,'text'),'预算'),
            (('scope','bindings',0,'candidateId'),'urn:source/BUDGET_FORM_TEMPLATE/X')]:
            with self.subTest(path=path):
                changed = deepcopy(corrected)
                target = changed
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                self.assertFalse(_replacement_targets(original, changed, data))

    def test_dictionary_repair_keeps_separate_scenarios_and_requires_the_full_name(self):
        from analysis_extension.query_comparison import _dictionary_comparison
        question = '按季度比较2028年线路及接入费的预算和实际'
        turn = SimpleNamespace(state={'request': question})
        plan = make_plan(turn, {'shared':['2028年'], 'items':[
            {'terms':[name],'scenario':scene,'periodText':'2028年'} for name in ('线路','接入费') for scene in ('预算','实际')]})
        plan['runs'] = [{'items':ids,'unassignedPhrases':['线路及接入费']} for ids,_ in requests(plan)]
        repaired = _dictionary_comparison(plan, question)
        self.assertEqual([(i['terms'],i['scenario']) for i in repaired['items']], [(['线路及接入费'],'预算'), (['线路及接入费'],'实际')])
        self.assertEqual(repaired['groups'], [[i['id'] for i in repaired['items']]])
        self.assertIsNone(_dictionary_comparison(plan, '分别比较线路和接入费两项的预算和实际'))
        named = deepcopy(plan)
        for run in named['runs']:
            run['unassignedPhrases'] = ['【线路/接入费】']
        composite = '比较【线路/接入费】的预算和实际'
        self.assertEqual([item['scenario'] for item in _dictionary_comparison(named, composite)['items']], ['预算','实际'])
        self.assertIsNone(_dictionary_comparison(named, composite + '，另查接入费。'))
        plan['runs'][1]['unassignedPhrases'] = ['其他科目']
        self.assertIsNone(_dictionary_comparison(plan, question))

    def test_only_a_requested_calculation_defers_delivery_of_the_source_table(self):
        from analysis_extension.query_comparison import calculation_quote
        items = [{'terms': ['服务费']}, {'terms': ['运费']}]
        self.assertEqual(calculation_quote('这两期服务费相差多少？', items), '相差多少')
        self.assertIsNone(calculation_quote('两期分别是多少', items))
        self.assertIsNone(calculation_quote('不用计算差额', items))
        self.assertIsNone(calculation_quote('资金差额是多少', [{'terms':['资金差额']}]))
        self.assertEqual(calculation_quote('请报出增幅', items, '增幅'), '增幅')
        with self.assertRaises(AnalysisError):
            calculation_quote('请报出增幅', items, '差额')
        turn, _ = query_turn([fact('f1', {}, '30')])
        plan = {'items':[], 'calculationQuote':'相差多少'}
        turn.state['comparisonPlan'] = plan
        with patch('analysis_extension.query_comparison.corrected_member_target',return_value=None), patch(
                'analysis_extension.direct_query_delivery._comparison_answer', return_value={'answer':'原值', 'emptyStatus':None}) as view:
            self.assertIsNone(source_answer(turn))
            self.assertIsNone(source_answer(turn, at_reply_end=True))
            self.assertIsNotNone(source_answer(turn, at_reply_end=True, reviewed_answer='相差 5 元'))
            view.return_value = {'answer':'无数据', 'emptyStatus':'NO_DATA'}
            self.assertEqual(source_answer(turn)['emptyStatus'], 'NO_DATA')
            turn.state['request'] = '10—12月表内已填多少，再给未填月份建议数。'
            self.assertIsNone(source_answer(turn, at_reply_end=True))
            turn.state['request'] = '只看10—12月表内已填多少，不需要建议。'
            self.assertEqual(source_answer(turn)['emptyStatus'], 'NO_DATA')

    def test_two_frozen_fees_with_their_confirmed_captions_each_keep_their_annual_comparison(self):
        scopes = {ref:{'captureRef':'cap','resultSetId':ref} for ref in ('a','b')}
        store = SimpleNamespace(get_source_view=lambda _, ref:{'selection':scopes[ref], 'rowCount':1},
                                get_capture=lambda *_:{})
        state = {'request':'把刚才两项分别和去年同期的实际数比一下', 'businessContexts':[
            {'kind':'DELIVERED','contextRef':'ctx', 'subjectScope':{'basis':'DELIVERED_BUSINESS_TABLES','selections':list(scopes.values())}}]}
        turn = SimpleNamespace(state=state,service=SimpleNamespace(owner='o',store=store))
        results = [{'resultSetId':ref,'context':{'formName':form}, 'resolvedTerms':[
            {'dimensionCode':'COST','term':'经费','label':'经费'}, {'dimensionCode':'MD_SCENE','term':'预算','label':'预算数','objectCode':'BUDGET'}],
            'rows':[{'dataPeriod':'2030N0001','dimensions':{'MD_SCENE':'BUDGET'}}]} for ref,form in [('a','甲表'),('b','乙表')]]
        items = []
        for i, ref in enumerate(scopes):
            items += [{'sourceRef':ref,'terms':[results[i]['context']['formName'],'经费','预算数'],'scenario':'预算数'},
                      {'sameAs':2*i+1, 'periodText':'去年同期','periodRequest':{'kind':'PERIOD','start':{'type':'YEAR','yearOffset':-1}},'scenario':'实际数'}]
        def binding(_, refs):
            return [{'sourceRef':refs[0]['sourceRef'],'contextRef':'ctx'}]
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture',return_value={'data':{'resultSets':results}}), patch(
                'analysis_extension.history_references.bind',side_effect=binding):
            pairs = [r for _,r in requests(make_plan(turn, {'items':items}))]
            for i,ref in enumerate(scopes):
                self.assertEqual(pairs[2*i]['basis'],{'kind':'FACTS','sourceRef':ref})
                self.assertEqual(pairs[2*i+1]['basis'],{'kind':'MEMBERS','sourceRef':ref})
                self.assertEqual(pairs[2*i+1]['scope']['periodRequest']['referencePeriod'],'2030N0001')
                self.assertEqual(pairs[2*i+1]['scope']['formNames'],[results[i]['context']['formName']])
            with self.assertRaisesRegex(AnalysisError,'逐项对照'):
                make_plan(turn, {'items':items[:2]})
            fresh = [{'form':r['context']['formName'], 'terms':['经费'], 'scenario':'实际数'} for r in results]
            self.assertEqual(len(make_plan(turn, {'items':fresh})['items']),2)
            changed = [{'sourceRef':ref, 'scenario':'实际数','periodText':'去年同期',
                        'periodRequest':{'kind':'PERIOD','start':{'type':'YEAR','yearOffset':-1}}} for ref in scopes]
            paired = make_plan(turn, {'items':changed})
            by_id = {i['id']:i for i in paired['items']}
            self.assertEqual([(by_id[old]['sourceRef'],by_id[new]['membersRef']) for old,new in paired['groups']],
                             [('a','a'),('b','b')])
            for question in ('把刚才两项分别查一下去年同期的实际数','把刚才两项分别和去年同期实际数比一下，只列实际数'):
                state['request']=question
                with self.subTest(question=question):
                    self.assertEqual(len(make_plan(turn,{'items':changed})['items']),2)
            state['request']='只比较刚才的甲表和去年同期的实际数'
            self.assertEqual(len(make_plan(turn, {'items':items[:2]})['items']),2)
            with self.assertRaisesRegex(AnalysisError,'指标与所选来源不符'):
                make_plan(turn, {'items':[{**items[0],'terms':['另一个科目']}, items[1]]})

    def test_independent_scene_captions_use_the_actual_question_spelling(self):
        from analysis_extension.query_comparison import batch_coverage
        state = {'request':'以全年预计减去1至11月的实际，计算12月预计','comparisonPlan':{'items':[
            {'id':'annual','terms':['服务费'],'scenario':'预计数'}, {'id':'months','terms':['服务费'],'scenario':'实际数'}]}}
        request = {'intentDraft':{'targets':[{'id':'annual'}]}}
        self.assertEqual(batch_coverage(state,request)['peers'],[{'targetId':'months','terms':[],'scenario':'实际'}])
        state['request']='以全年预计减去实际值'
        self.assertIsNone(batch_coverage(state,request))

    def test_generated_form_and_member_caption_uses_the_previously_observed_form(self):
        selections = [{'captureRef':'prior','resultSetId':v} for v in ('A','B')]
        state = {'request':'比较甲表和乙表的服务费预算与实际','selectedResultScope':{'selections':selections}}
        captured = {'originalToolName':'execute_budget_query'}
        turn = SimpleNamespace(state=state,service=SimpleNamespace(owner='owner',store=SimpleNamespace(get_capture=lambda *_:captured)))
        results = [{'resultSetId':code,'context':{'formName':name},
                    'resolvedTerms':[{'dimensionCode':'EXPENSE','term':'服务费'}]} for code,name in [('A','甲表'),('B','乙表')]]
        items = [{'terms':[name+'·服务费'],'scenario':'实际数'} for name in ('甲表','乙表')]
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture',return_value={'data':{'resultSets':results}}):
            built = make_plan(turn,{'items':items})['items']
            self.assertEqual([(i['form'],i['terms']) for i in built],[('甲表',['服务费']),('乙表',['服务费'])])
            results[1]['resolvedTerms'] = [{'dimensionCode':'EXPENSE','term':'乙表·服务费'}]
            unchanged = make_plan(turn,{'items':items})['items'][1]
            self.assertNotIn('form',unchanged)
            self.assertEqual(unchanged['terms'],['乙表·服务费'])

    def test_form_qualified_caption_in_a_followup_uses_only_unique_observed_names(self):
        question = '这笔数据和乙单位同期比较'
        ctx = {'contextRef':'previous','kind':'DELIVERED','subjectScope':{'selections':[{'captureRef':'p','resultSetId':'a'}]}}
        state = {'request':question,'businessContexts':[ctx]}
        cap = {'originalToolName':'execute_budget_query'}
        turn = SimpleNamespace(state=state,service=SimpleNamespace(owner='owner',store=SimpleNamespace(get_capture=lambda *_:cap)))
        result = {'resultSetId':'a','context':{'formName':'运营-费用'},'resolvedTerms':[{'dimensionCode':'FEE','term':'线路费'}]}
        caption = '运营-费用 - 线路费'
        declaration = {'items':[{'terms':[caption],'dimensions':{'机构':[member]}} for member in ('甲单位','乙单位')]}
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture',return_value={'data':{'resultSets':[result]}}):
            plan = make_plan(turn,declaration,context={'mode':'CONTINUE','contextRefs':['previous']})
            from analysis_extension.query_comparison import confirmed_coordinate_terms
            state['comparisonPlan'] = plan
            for _,query in requests(plan):
                self.assertEqual(query['scope']['formNames'],['运营-费用'])
                self.assertEqual(query['intentDraft']['targets'][0]['businessPhrases'],[{'text':'线路费'}])
                with patch('analysis_extension.source_views.register',return_value={'sourceRef':'source'}) as register, patch(
                        'analysis_extension.query_lineage.scope_terms',return_value=['运营-费用']) as evidence:
                    self.assertEqual(confirmed_coordinate_terms(turn,'budget-connection',query),['运营-费用'])
                    register.assert_called_once_with(turn,{'captureRef':'p','resultSetId':'a'})
                    evidence.assert_called_once_with(turn,'budget-connection',{'scope':{'formNames':['运营-费用']}},'source')
            for context in ({'mode':'CONTINUE','contextRefs':['other']},{'mode':'NEW'}):
                self.assertNotIn('form',make_plan(turn,declaration,context=context)['items'][0])
            state['request'] = question + '，查“' + caption + '”'
            self.assertEqual(make_plan(turn,declaration)['items'][0]['terms'],[caption])
            state['request'] = question
            result['resolvedTerms'].append({'dimensionCode':'EXACT_NAME','term':caption})
            self.assertNotIn('form',make_plan(turn,declaration)['items'][0])

    def test_equivalent_retry_can_rename_targets_but_cannot_change_the_query_scope(self):
        from analysis_extension.query_comparison import _replacement_targets
        original = {'purpose':'QUERY','scope':{'periodCode':'2030Y0011'},'intentDraft':{
            'sharedConditions':[{'text':'《费用表》'}], 'targets':[
                {'id':i, 'businessPhrases':[{'text':term}], 'periodText':'十一月'}
                for i, term in [('fee','服务费'),('rent','租金')]]}}
        corrected = deepcopy(original)
        corrected['intentDraft']['sharedConditions'][0]['text'] = '费用表'
        corrected['intentDraft']['targets'].reverse()
        for i, target in enumerate(corrected['intentDraft']['targets']):
            target['id'] = f'new{i}'
        self.assertEqual(_replacement_targets(original, corrected), {'new0':'rent','new1':'fee'})
        corrected['scope']['periodCode'] = '2030Y0012'
        self.assertEqual(_replacement_targets(original, corrected), {})
    def test_monthly_values_and_confirmed_empty_months_follow_source_dates_without_amount_ranking(self):
        from analysis_extension.query_comparison import matching_sources
        turn, _ = query_turn([])
        months = (5, 3, 4)
        plan = make_plan(turn, {'items': [
            {'terms': ['服务费'], 'periodRequest': {'kind': 'PERIOD', 'start': {'type': 'MONTH', 'year': 2030, 'period': m}}}
            for m in months]})
        captures = {}
        plan['runs'] = []
        for item, month, amount in zip(plan['items'], months, (None, '200.00', '100.00')):
            key = item['id']
            capture = deepcopy(turn.service.store.get_capture(None, 'c'))
            capture.update(captureRef=key, turnKey='current')
            data = capture['response']['data']
            data['targets'][0]['logicalTargetId'] = key
            data['resultSets'][0]['rows'] = [fact(key, {'DATATIME': f'2030Y{month:04}'}, amount,
                                                  valueState='NO_DATA' if amount is None else 'PRESENT')]
            captures[key] = capture
            plan['runs'].append({'items': [key], 'refs': [key]})
        turn.service.store = SimpleNamespace(get_capture=lambda _, ref: captures[ref])
        turn.state.update(turnKey='current', queryCaptureRefs=list(captures), comparisonPlan=plan,
                          queryIntent={'order': '按月份先后顺序'})
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', side_effect=lambda cap: cap['response']):
            self.assertEqual(set(matching_sources(turn, plan)), set(captures))
            answer = source_answer(turn)['answer']
            self.assertLess(answer.index('2030年3月'), answer.index('2030年5月'))
            self.assertIn('无数据', answer)
            turn.state['queryIntent']['order'] = '按数据时期降序'
            answer = source_answer(turn)['answer']
            self.assertLess(answer.index('2030年5月'), answer.index('2030年3月'))
            turn.state['queryIntent']['order'] = '按月度金额降序'
            self.assertFalse(matching_sources(turn, plan))

    def test_month_shared_by_two_fees_goes_to_the_calendar_coordinate(self):
        turn = SimpleNamespace(state={'request': '查上海久其2026年11月通讯费和车辆费用的实际支出。'})
        declaration = {'shared': ['2026年11月', '上海久其', '实际'], 'items': [{'terms':['通讯费']}, {'terms':['车辆费用']}]}
        _, request = next(requests(make_plan(turn, declaration)))
        self.assertEqual(request['scope']['periodRequest'], {'kind':'PERIOD','start':{'type':'MONTH','period':11,'year':2026}})
        self.assertEqual(request['intentDraft']['sharedConditions'], [{'text':'上海久其'}, {'text':'实际'}])
        self.assertEqual([t['periodText'] for t in request['intentDraft']['targets']], ['2026年11月'] * 2)
        turn.state['request'] = '查截至2026年11月通讯费和车辆费用的累计支出。'
        _, cumulative = next(requests(make_plan(turn, declaration)))
        self.assertNotIn('periodRequest', cumulative['scope'])
    def test_unresolved_model_search_title_can_be_retried_only_with_the_requested_members_bound(self):
        from analysis_extension.query_comparison import _unbound_shared_titles
        plan = {'items':[{'id':'left'}, {'id':'right'}], 'shared':['巡检费','基础保障']}
        request = {'question':'对照两张费用表中的巡检费'}
        def bound(target):
            return {'logicalTargetId':target,'titleTerms':['基础保障'],
                    'allOf':[{'term':'巡检费','anyOf':[{'baseDataCode':'FEE','objectCode':'A1'}]}]}
        raw = {'status':'FAILED','error':{'code':'BUDGET_TARGET_UNRESOLVED'},
               'data':{'targets':[bound('left'), bound('right')]}}
        self.assertEqual(_unbound_shared_titles(plan,request,raw), {'基础保障'})
        for change in ({'question':'对照基础保障中的两笔巡检费'}, {'contextText':'上一问指定了基础保障'},
                       {'conditionContext':{'conditions':[{'text':'基础保障'}]}}):
            self.assertFalse(_unbound_shared_titles(plan,{**request,**change},raw))
        raw['data']['targets'][1]['allOf'] = []
        self.assertFalse(_unbound_shared_titles(plan,request,raw))

    def test_common_annual_caption_is_a_period_and_a_compound_measure_is_not_one(self):
        from analysis_extension.budget_period_selection import remove_repeated_period_condition
        turn = SimpleNamespace(state={'request':'看2026 年全年两类费用'})
        plan = make_plan(turn,{'shared':['2026年全年','全年费用'],'items':[{'terms':['甲']},{'terms':['乙']}]})
        _,request = next(requests(plan))
        self.assertEqual(request['scope']['periodRequest'],{'kind':'PERIOD','start':{'type':'YEAR','year':2026}})
        self.assertEqual(request['intentDraft']['sharedConditions'],[{'text':'全年费用'}])
        request['contextText'] = '上轮已确认2026 年全年'
        request['intentDraft']['sharedConditions'] += [{'text':'2026年全年'},{'text':'2025年全年'}]
        remove_repeated_period_condition(request)
        self.assertEqual(request['intentDraft']['sharedConditions'],[{'text':'全年费用'},{'text':'2025年全年'}])

    def test_quarterly_comparison_binds_the_compound_name_and_each_scenario(self):
        question = '按季度比较2026年线路及接入费的预算和实际'
        turn = SimpleNamespace(state={'request': question})
        plan = make_plan(turn, {'shared': ['2026年各季度', '线路及接入费'], 'items': [
            {'terms': ['线路', '接入费'], 'scenario': scene} for scene in ('预算', '实际')]})
        generated = [request for _, request in requests(plan)]
        self.assertEqual(2, len(generated))
        for request, scene in zip(generated, ('预算', '实际')):
            self.assertEqual(['季度'], request['groupBy'])
            self.assertEqual({'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': 2026}}, request['scope']['periodRequest'])
            self.assertEqual([{'text': '线路及接入费'}], request['intentDraft']['targets'][0]['businessPhrases'])
            self.assertEqual([{'text': scene}], request['intentDraft']['sharedConditions'])
        separate = make_plan(turn, {'items': [{'terms': ['线路']}, {'terms': ['接入费']}]})
        self.assertEqual([['线路'], ['接入费']], [item['terms'] for item in separate['items']])

    def test_followup_source_caption_can_repeat_the_proven_date_and_scene(self):
        from analysis_extension.query_comparison import _reuse_observed_period
        row = {'dataPeriod':'2030N0001','dimensions':{'DATATIME':'2030N0001','MD_SCENE':'FORECAST'},
               'dimensionNames':{'MD_SCENE':'预计数'}}
        period = {'kind':'PERIOD','start':{'type':'YEAR','year':2030}}
        original = {'periodText':'2030年全年预计','periodRequest':period, 'dimensions':{'机构':['西区']}}
        repeated = deepcopy(original)
        _reuse_observed_period(repeated, {'rows':[row]}, '对比西区同一时期的预计')
        self.assertEqual(repeated, {'dimensions':{'机构':['西区']}})
        for other in ({'periodText':'2030年实际'}, {'periodRequest':{'kind':'PERIOD','start':{'type':'YEAR','year':2031}}}):
            scope = {**original, **other}
            _reuse_observed_period(scope, {'rows':[row]}, '对比西区同一时期的预计')
            self.assertEqual(scope, {**original, **other})

    def test_dated_display_instruction_is_not_a_search_condition(self):
        text = '按季度列出服务及维护费和材料费，保留季度结算费口径。'
        turn = SimpleNamespace(state={'request':text})
        plan = make_plan(turn, {'shared':['按季度列出','季度结算费'],
                                'items':[{'terms':['服务及维护费']},{'terms':['材料费']}]})
        self.assertEqual(plan['groupBy'], ['季度'])
        self.assertEqual(plan['shared'], ['季度结算费'])
        _, query = next(requests(plan))
        self.assertEqual([r['text'] for r in query['intentDraft']['sharedConditions']], ['季度结算费'])

    def test_quarter_items_keep_an_explicit_presentation_grain(self):
        question = '按季度并列对比2026年服务费的预算数和实际数，说明第四季度覆盖哪些月份。'
        points = [{'terms':['服务费'], 'periodText':'2026年', 'scenario':scene, 'periodRequest':
                   {'kind':'PERIOD','start':{'type':'QUARTER','year':2026,'period':q}}}
                  for q in range(1,5) for scene in ('预算数', '实际数')]
        def build(text):
            return [req for _,req in requests(make_plan(SimpleNamespace(state={'request':text}), {'items':points}))]
        self.assertTrue(all(req.get('groupBy') == ['季度'] for req in build(question)))
        self.assertTrue(all('groupBy' not in req for req in build(question.replace('按季度', '不要按季度'))))

    def test_period_only_lookup_reuses_exact_confirmed_shared_measure(self):
        turn = SimpleNamespace(state={'request':'比较2025年1—3月和2026年1—3月','previousQueryIntent':{'metric':'保养费'}})
        items = [{'terms':[str(y)+'年第一季度'],'periodText':str(y)+'年1—3月'} for y in (2025,2026)]
        plan = make_plan(turn,{'items':items,'shared':['保养费']})
        self.assertEqual([item['terms'] for item in plan['items']],[['保养费'],['保养费']])
        self.assertEqual([item['periodRequest']['start']['year'] for item in plan['items']],[2025,2026])
        with self.assertRaisesRegex(AnalysisError,'科目名'):
            make_plan(turn,{'items':items,'shared':['另一费用']})

    def test_two_scenarios_requery_the_same_selected_member_at_a_new_period(self):
        month_range = {'kind': 'RANGE', 'start': {'type': 'MONTH', 'year': 2028, 'period': 1},
                       'end': {'type': 'MONTH', 'year': 2028, 'period': 6}}
        question = '这项费用1—6月预算多少，实际支出多少？'
        archive = {'selection': {'captureRef': 'c', 'resultSetId': 'r'}, 'rowCount': 1}
        store = SimpleNamespace(get_capture=lambda *_: {}, get_source_view=lambda *_: archive)
        turn = SimpleNamespace(state={'request': question}, service=SimpleNamespace(owner='o', store=store))
        native = {'data': {'resultSets': [{'resultSetId': 'r', 'context': {'formName': '费用明细'},
                  'resolvedTerms': [{'term': '服务费', 'dimensionCode': 'FEE'},
                                    {'term': '预计数', 'dimensionCode': 'MD_SCENE'}],
                  'rows': [{'dataPeriod': '2028N0001', 'dimensions': {'MD_SCENE': 'FORECAST'}}]}]}}
        declaration = {'items': [
            {'sourceRef': 'annual', 'scenario': '预计数', 'scenarioQuote': '预算',
             'periodText': '1—6月', 'periodRequest': month_range},
            {'sameAs': 1, 'scenario': '实际数', 'scenarioQuote': '实际支出'}]}
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', return_value=native), patch(
                'analysis_extension.history_references.bind', return_value=[{'sourceRef': 'annual'}]):
            plan = make_plan(turn, declaration)
        self.assertEqual(declaration['items'][0]['scenario'], '预计数')
        queries = [request for _, request in requests(plan)]
        self.assertEqual(len(queries), 2)
        for query, scene in zip(queries, ('预算数', '实际数')):
            self.assertEqual(query['basis'], {'kind': 'MEMBERS', 'sourceRef': 'annual'})
            self.assertEqual(query['scope']['periodRequest'], month_range)
            self.assertEqual(query['scope']['formNames'], ['费用明细'])
            self.assertEqual(query['intentDraft']['sharedConditions'], [{'text': scene}])
            self.assertEqual(query['intentDraft']['targets'][0]['businessPhrases'], [{'text': '服务费'}])

    def test_comparison_without_confirmed_source_cannot_inherit_by_position(self):
        with self.assertRaisesRegex(AnalysisError, '前一项已绑定'):
            make_plan(None, {'items': [{'terms': ['服务费']}, {'sameAs': 1, 'scenario': '实际数'}]})

    def test_replacing_an_organization_reuses_the_period_form_and_unmodified_dimensions(self):
        source = {'rowCount':1,'selection':{'captureRef':'cap','resultSetId':'r'},
                  'sourceIdentity':{'connectionFingerprint':'east'},
                  'contexts':[{'formName':'费用表','taskName':'年度预算'}]}
        period = {'kind':'PERIOD','start':{'type':'YEAR','year':2026}}
        store = SimpleNamespace(get_capture=lambda *_:{'request':{'scope':{'periodRequest':period}}},
                                get_source_view=lambda *_:source)
        turn = SimpleNamespace(state={'request':'与另一家单位相比'},service=SimpleNamespace(owner='o',store=store))
        receipt = {'data':{'resultSets':[{'resultSetId':'r','context':{'formName':'费用表','taskName':'年度预算'},
                    'resolvedTerms':[{'term':'费用甲','dimensionCode':'FEE'},{'term':'上海','dimensionCode':'MD_ORG'},
                                     {'term':'预计','dimensionCode':'MD_SCENE'}],
                    'rows':[{'dataPeriod':'2026N0001','dimensions':{'MD_ORG':'sh','MD_SCENE':'FORECAST','FEE':'01','MD_CURRENCY':'CNY'},
                             'dimensionNames':{'MD_ORG':'上海','MD_SCENE':'预计数','MD_CURRENCY':'人民币'}}]}]}}
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture',return_value=receipt), patch(
                'analysis_extension.history_references.bind',return_value=[{'sourceRef':'original','contextRef':'ctx'}]):
            for caption, expected_bound in (('2026 年全年预计', True), ('预计数2026年', True),
                                            ('2025年全年预计', False), ('2026年全年实际', False),
                                            ('2026年9月预计', False), ('2026年全年预计采购', False)):
                same_metric = make_plan(turn, {'shared':[caption], 'items':[
                    {'sourceRef':'original'}, {'sameAs':1,'dimensions':{'机构':['广东']}}]})
                (_, _), (_, new_query) = list(requests(same_metric))
                filters = [p['text'] for p in new_query['intentDraft']['sharedConditions']]
                self.assertEqual(caption not in filters, expected_bound, caption)
                self.assertIn('预计数', filters)
                self.assertEqual(new_query['scope']['periodRequest'], period)
            for org_hint in ('机构','组织机构','单位','MD_ORG'):
                plan=make_plan(turn,{'items':[{'sourceRef':'original'}, {'sameAs':1,'dimensions':{org_hint:['广东']}}]})
                (a,frozen),(b,fresh)=list(requests(plan))
                self.assertEqual(frozen['basis'],{'kind':'FACTS','sourceRef':'original'})
                self.assertEqual(fresh['basis'],{'kind':'INTENT'})
                self.assertEqual(fresh['scope'],{'formNames':['费用表'],'taskNames':['年度预算'],'periodRequest':period})
                scopes={d['dimensionHint']:d['selector']['members'] for d in fresh['intentDraft']['dimensionScopes']}
                self.assertEqual(scopes,{org_hint:['广东'],'MD_CURRENCY':['人民币']})
                self.assertEqual(fresh['intentDraft']['sharedConditions'],[{'text':'预计数'}])
                self.assertNotIn('上海',str(fresh))
                self.assertEqual(fresh['intentDraft']['targets'][0]['businessPhrases'],[{'text':'费用甲'}])
                turn.state['comparisonPlan'] = plan
                origin = {'connectionFingerprint':'east'}
                authorized = confirmed_coordinate_terms(turn,origin,fresh)
                self.assertCountEqual(authorized,['费用表','年度预算','人民币'])
                altered = deepcopy(fresh)
                altered['intentDraft']['dimensionScopes'][1]['selector']['members'] = ['另一币种']
                self.assertNotIn('另一币种',confirmed_coordinate_terms(turn,origin,altered))
                with self.assertRaisesRegex(AnalysisError,'工具连接'):
                    confirmed_coordinate_terms(turn,{'connectionFingerprint':'elsewhere'},fresh)
            receipt['data']['resultSets'][0]['context']['dimensions'] = [
                {'code':'MD_CURRENCY','origin':'FORM_DEFAULT','value':'CNY'}]
            inherited = make_plan(turn,{'items':[{'sourceRef':'original'}, {'sameAs':1,'dimensions':{'机构':['广东']}}]})
            self.assertEqual(inherited['items'][1]['expectedDefaults'],{'MD_CURRENCY':'CNY'})
            self.assertEqual(inherited['items'][1]['dimensions'],{'机构':['广东']})
    def test_split_queries_send_only_literals_exclusive_to_a_different_registered_lookup(self):
        from analysis_extension.query_comparison import batch_coverage
        turn = SimpleNamespace(state={'request': '比较2026年材料甲维修费预算和去年同期实际数'})
        plan = make_plan(turn, {'shared': ['材料甲'], 'items': [
            {'terms': ['维修费'], 'periodText': '2026年', 'scenario': '预算'},
            {'terms': ['维修费'], 'periodText': '去年同期', 'scenario': '实际数',
             'periodRequest': {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': 2025}}}]})
        turn.state['comparisonPlan'] = plan
        (current, _), (prior, request) = list(requests(plan))
        self.assertEqual(batch_coverage(turn.state, request), {'targetIds': prior, 'peers': [
            {'targetId': current[0], 'terms': [], 'scenario': '预算', 'periodText': '2026年'}]})
        self.assertIsNone(batch_coverage(turn.state, {'intentDraft': {'targets': [{'id': 'unrelated'}]}}))
        self.assertIsNone(batch_coverage(turn.state, {'intentDraft': {'targets': [{'id': i} for i in current+prior]}}))
        for caption in ('2025年', '去年同期'):
            with self.subTest(caption=caption), self.assertRaisesRegex(AnalysisError, 'periodRequest'):
                make_plan(turn, {'items': [{'terms': ['维修费'], 'periodText': '2026年'},
                                            {'terms': ['维修费'], 'periodText': caption}]})

    def test_source_pair_preserves_new_shared_filters_and_wraps_one_period_point(self):
        turn = SimpleNamespace(state={'request': '把刚才两项与去年同期比较'}, service=SimpleNamespace(owner='o',
            store=SimpleNamespace(get_source_view=lambda *_: {'selection':{'captureRef':'c','resultSetId':'r'},'rowCount':2},
                                  get_capture=lambda *_: {})))
        data = {'data': {'resultSets':[{'resultSetId':'r','context':{'formName':'采购明细'},
            'resolvedTerms':[{'dimensionCode':'物料','term':'矿石'}], 'rows':[
                {'dataPeriod':'2024N0001','dimensionNames':{'组织':'集团','部门':'供应'}},
                {'dataPeriod':'2024N0001','dimensionNames':{'组织':'集团','部门':'采购'}}]}]}}
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', return_value=data), patch(
                'analysis_extension.history_references.bind', return_value=[{'sourceRef':'s','contextRef':'ctx'}]):
            plan = make_plan(turn, {'shared':['集团','矿石','供应','零售'], 'items':[
                {'sourceRef':'s'}, {'sameAs':1,'mention':'刚才两项','periodText':'去年同期',
                                     'periodRequest':{'type':'YEAR','yearOffset':-1}}]})
        self.assertEqual(plan['items'][0]['contextRef'], 'ctx')
        _, query = list(requests(plan))[1]
        self.assertEqual(query['scope']['periodRequest'], {'kind':'PERIOD','start':{'type':'YEAR','yearOffset':-1},
                                                          'referencePeriod':'2024N0001'})
        self.assertEqual(query['intentDraft']['sharedConditions'], [{'text':'供应'}, {'text':'零售'}])

    def test_source_pairs_bind_the_selected_form_and_relative_period(self):
        from analysis_extension.query_comparison import _requery_conditions
        source = {'selection': {'captureRef': 'cap', 'resultSetId': 's'}, 'rowCount': 1}
        turn = SimpleNamespace(service=SimpleNamespace(owner='o', store=SimpleNamespace(
            get_source_view=lambda owner, ref: source, get_capture=lambda owner, ref: {})), state={'request':'与上年同期比较'})
        native = {'data': {'resultSets': [{'resultSetId':'s', 'context': {'formName': '费用明细'},
            'resolvedTerms': [{'dimensionCode':'MD_EXP','term':'服务费'}, {'dimensionCode':'MD_SCENE','term':'预算'}],
            'rows':[{'dataPeriod':'2024J0003'}]}]}}
        period = {'kind':'PERIOD','start':{'type':'QUARTER','yearOffset':-1}}
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', return_value=native), patch(
                'analysis_extension.history_references.bind', return_value=[{'sourceRef':'archive'}]):
            plan = make_plan(turn, {'items': [{'sourceRef':'archive'}, {'sameAs':1,'periodText':'上年同期',
                                              'periodRequest':period,'scenario':'实际数'}]})
            new = list(requests(plan))[1][1]
            self.assertEqual(new['basis'], {'kind':'MEMBERS','sourceRef':'archive'})
            self.assertEqual(new['scope']['periodRequest']['referencePeriod'], '2024J0003')
            self.assertEqual(new['scope']['formNames'], ['费用明细'])
            self.assertEqual(new['intentDraft']['targets'][0]['businessPhrases'], [{'text':'服务费'}])
            self.assertEqual(new['intentDraft']['sharedConditions'], [{'text':'实际数'}])
            native['data']['resultSets'][0]['rows'].append({'dataPeriod':'2024J0004'})
            with self.assertRaisesRegex(AnalysisError, '多个数据时期'):
                _requery_conditions(turn, 'archive', {'periodRequest':period})

    def test_compiles_only_declared_groups_and_target_owned_dimensions(self):
        plan = make_plan(None, {'shared': ['材料'], 'items': [
            {'terms': ['收入'], 'dimensions': {'渠道': ['零售']}},
            {'terms': ['费用']}, {'terms': ['销量'], 'form': '销售表'}], 'groups': [[1, 2], [1, 3]]})
        (ids, first), (last, second) = list(requests(plan))
        self.assertEqual(first['intentDraft']['relations'], [{'type': 'COMPARE', 'targetIds': ids}])
        self.assertEqual(first['intentDraft']['dimensionScopes'][0]['targetIds'], ids[:1])
        self.assertEqual(second['scope'], {'formNames': ['销售表']})
        self.assertEqual(second['intentDraft']['relations'], [])
        self.assertEqual(plan['groups'], [ids, [ids[0], last[0]]])
        with self.assertRaises(AnalysisError):
            make_plan(None, {'items': [{'terms': [str(i)]} for i in range(3)], 'groups': [[1, 2]]})

    def test_same_source_two_new_scenarios_do_not_add_the_old_annual_value(self):
        turn = SimpleNamespace(state={'request': '这项费用 2028年1—3月的预算和实际各是多少'}, service=SimpleNamespace(
            owner='o', store=SimpleNamespace(get_source_view=lambda *_: {'selection': {'captureRef':'c','resultSetId':'r'},
                                                                          'rowCount':1}, get_capture=lambda *_: {})))
        native={'data':{'resultSets':[{'resultSetId':'r','context':{'formName':'部门费用表'},
                    'resolvedTerms':[{'term':'维护费','dimensionCode':'MD_COST'},{'term':'预算','dimensionCode':'MD_SCENE'}],
                    'rows':[{'dataPeriod':'2028N0001','dimensionNames':{'MD_ORG':'单位甲'}}]}]}}
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture',return_value=native), patch(
                'analysis_extension.history_references.bind',return_value=[{'sourceRef':'saved','contextRef':'ctx'}]) as bind:
            plan=make_plan(turn,{'shared':['部门费用表','单位甲'],'items':[
                  {'sourceRef':'saved','scenario':'预算','periodText':'2028年1—3月'},
                  {'mention':'这项费用','scenario':'实际','periodText':'2028年1—3月'}]})
        actual=list(requests(plan))
        self.assertEqual(2,len(actual))
        for (_, req), scene in zip(actual, ('预算','实际')):
            self.assertEqual({'kind':'MEMBERS','sourceRef':'saved'},req['basis'])
            self.assertEqual(['部门费用表'],req['scope']['formNames'])
            self.assertEqual(3,req['scope']['periodRequest']['end']['period'])
            self.assertEqual([{'text':'维护费'}],req['intentDraft']['targets'][0]['businessPhrases'])
            self.assertEqual([{'text':scene}],req['intentDraft']['sharedConditions'])
        self.assertTrue(all(call.args[1][0]['use']=='MEMBERS' for call in bind.call_args_list))

    def test_frozen_and_new_reads_keep_their_own_basis(self):
        with patch('analysis_extension.history_references.bind', return_value=[{'sourceRef': 'source-a'}]):
            plan = make_plan(None, {'items': [{'mention': '刚才'}, {'terms': ['供货量']}]})
        frozen, fresh = list(requests(plan))
        self.assertEqual(frozen[1]['basis'], {'kind': 'FACTS', 'sourceRef': 'source-a'})
        self.assertEqual(fresh[1]['basis'], {'kind': 'INTENT'})
        self.assertNotIn('intentDraft', frozen[1])

    def test_literal_mention_on_new_items_keeps_the_same_lookup(self):
        turn = SimpleNamespace(state={'request': '比较零售销量与批发销量'})
        items = [{'terms': ['零售'], 'mention': '零售销量'}, {'terms': ['批发']}]
        plan = make_plan(turn, {'items': items})
        self.assertEqual(plan, make_plan(turn, {'items': [{'terms': ['零售']}, {'terms': ['批发']}]}))
        with self.assertRaises(AnalysisError):
            make_plan(turn, {'items': [{**items[0], 'mention': '批发销量'}, items[1]]})
        with patch('analysis_extension.history_references.bind',
                   side_effect=AnalysisError('NOT_FOUND', '来源不属于该会话。')), self.assertRaises(AnalysisError):
            make_plan(turn, {'items': [{**items[0], 'sourceRef': 'archive'}, items[1]]})

    def test_independent_receipts_mixed_with_empty_duplicate_and_foreign_receipts(self):
        turn, data = query_turn([fact('f1', {}, '1250.00')])
        turn.state['turnKey'] = 'current'
        plan = make_plan(turn, {'items': [{'terms': ['甲项']}, {'terms': ['乙项'], 'form': '表乙'}]})
        a, b = (item['id'] for item in plan['items'])
        first = turn.service.store.get_capture(None, 'c')
        first.update(turnKey='current', captureRef='a', connectionFingerprint='conn')
        first['response']['data']['targets'][0]['logicalTargetId'] = a
        second = deepcopy(first)
        second.update(captureRef='b')
        second['response']['data']['targets'][0].update(logicalTargetId=b, label='另一指标')
        second['response']['data']['resultSets'][0]['rows'] = []
        captures = {'a': first, 'b': second, 'other': dict(second, turnKey='older')}
        turn.service.store = SimpleNamespace(get_capture=lambda _, ref: captures[ref])
        plan['runs'] = [{'items': [a], 'refs': ['a', 'a']}, {'items': [b], 'refs': ['other']}]
        turn.state.update(queryTargets=[a, b], queryCaptureRefs=['a','b','other'], comparisonPlan=plan)
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', side_effect=lambda c: c['response']):
            self.assertIsNone(source_answer(turn))
            partial = source_answer(turn, at_reply_end=True)
            self.assertTrue(partial['incomplete'])
            self.assertIn('乙项', partial['answer'])
            plan['runs'][1]['refs'] = ['b']
            answer = source_answer(turn)
            self.assertIsNone(answer['emptyStatus'])
            self.assertEqual(answer['refs'], ['a','b'])
            self.assertIn('1,250.00', answer['answer'])
            self.assertIn('无数据', answer['answer'])
            self.assertIn('1,250.00', answer['material'])
            plan['items'][0]['expectedDefaults'] = {'MD_CURRENCY':'unconfirmed'}
            self.assertIsNone(source_answer(turn))
            del plan['items'][0]['expectedDefaults']
            self.assertEqual(answer['answer'].count('**查询条件**'), 1)
            first['response']['data']['resultSets'][0]['rows'] = []
            self.assertEqual(source_answer(turn)['emptyStatus'], 'NO_DATA')

    def test_partial_receipt_preserves_only_proven_independent_items(self):
        turn, _ = query_turn([fact('f1', {}, '15.00')])
        plan = make_plan(turn, {'items': [{'terms':['服务费']}, {'terms':['运费']}]})
        a,b = [i['id'] for i in plan['items']]
        cap = turn.service.store.get_capture(None,'c')
        cap.update(turnKey='turn', captureRef='c')
        raw = cap['response']
        raw['status'] = 'PARTIAL'
        data = raw['data']
        data.update(complete=False, unresolvedGroups=[{'code':'TARGET_DISCOVERY_UNRESOLVED','diagnostics':{'logicalTargetId':b}}])
        data['targets'][0]['logicalTargetId'] = a
        plan['runs'] = [{'items':[a,b], 'refs':['c']}]
        turn.state.update(turnKey='turn', comparisonPlan=plan)
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', return_value=raw):
            self.assertIsNone(source_answer(turn))
            result = source_answer(turn, at_reply_end=True)
            self.assertTrue(result['incomplete'])
            self.assertIn('15.00', result['answer'])
            self.assertIn('运费',result['answer'])
            data['unresolvedGroups'][0]['code'] = 'BATCH_QUERY_FAILED'
            self.assertNotIn('15.00',source_answer(turn, at_reply_end=True)['answer'])
            data['targets'].append({'id': 'failed-physical', 'logicalTargetId': b})
            data['unresolvedGroups'][0]['diagnostics'] = {'failedAmountTargetIds': ['failed-physical']}
            row = data['resultSets'][0]['rows'][0]
            row['originRefs'] = ['successful-amount-read']
            self.assertIn('15.00', source_answer(turn, at_reply_end=True)['answer'])
            row['valueState'] = 'NOT_LOADED'
            self.assertNotIn('15.00', source_answer(turn, at_reply_end=True)['answer'])

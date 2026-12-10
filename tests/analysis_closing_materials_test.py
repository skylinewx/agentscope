"""Regression boundaries for using selected application receipts in budget follow-ups."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from analysis_extension import forecast_delivery
from analysis_extension.allocation_evidence import history_bound_members, task_allocation_window
from analysis_extension.composition_materials import direct_components


def receipt(rows):
    context = {'formName':'费用', 'taskName':'年报', 'target':{'formBindingKey':'form'},
               'baseContext':{'sourceId':'source', 'snapshotId':'s'}}
    return {'status':'SUCCEEDED', 'data':{'complete':True, 'resultSets':[{'context':context,'rows':rows}]}}


def row(period, scene, value):
    return {'factId':period+scene,'measureCode':'amount','unit':'元','value':value,
            'valueState':'NO_DATA' if value is None else 'PRESENT',
            'dimensions':{'DATATIME':period,'MD_SCENE':scene,'MD_ORG':'u','fee':'x'},
            'dimensionNames':{'MD_ORG':'u','fee':'经费'}}


class ClosingMaterialsTest(TestCase):
    def test_closeout_covers_the_calendar_and_preserves_additional_requests(self):
        request = '2030年全年预计、1—9月实际累计和剩余四季度的预计合计是多少？'
        forecast = {'asOf':'2030Y0009', 'periods':[f'2030Y{i:04}' for i in (10,11,12)],
                    'annual':'1000', 'actual':'899.99', 'value':'100.01', 'filed':{}, 'unit':'元',
                    'sourceRefs':['year','closed','open'], 'proofRef':'form', 'scope':{'metric':'专线费'},
                    'method':'ANNUAL_FORECAST_LESS_ACTUALS'}
        state = {'request':request, 'closingForecast':forecast}
        checked = forecast_delivery.verified_closing_summary(state)
        self.assertEqual(checked['deliveredCaptureRefs'], ['year','closed','open','form'])
        self.assertIn('100.01', checked['answer'])
        for extra in ({'request':request+'请给一份报告。'}, {'request':request+'请列逐月明细。'},
                      {'request':request.replace('9月','8月')}, {'closingForecast':{**forecast, 'proofRef':None}},
                      {'objectives':[{'capability':'INVESTIGATE'}]}, {'blocked':{'reason':'scope'}},
                      {'executionPolicy':{'computations':False}}):
            with self.subTest(extra=extra):
                self.assertIsNone(forecast_delivery.verified_closing_summary({**state, **extra}))
        follow = {'request':'把10—12月已填金额与未填的分月建议分别列出。', 'forecastFollowup':forecast}
        text = forecast_delivery.verified_closing_summary(follow)['answer']
        self.assertEqual(text.count('未填 |'), 3)
        self.assertEqual(text.count('33.34'), 2)
        self.assertEqual(text.count('33.33'), 1)
        self.assertIsNone(forecast_delivery.verified_closing_summary({**follow, 'request':follow['request']+'按历史占比分摊。'}))

    def test_reviewed_closing_keeps_the_scenario_and_the_reason_for_the_amount(self):
        forecast = {'method':'ANNUAL_FORECAST_LESS_ACTUALS'}
        source = '四季度预计按全年预计减去实际计算，属于测算值。其他科目属于测算值。'
        self.assertEqual(forecast_delivery.reviewed_forecast_wording(source, forecast),
                         '四季度预计按全年预计减去实际计算，业务情景为预计数。其他科目属于测算值。')
        for sentence in ('四季度预计按差额推算。', '预计数不属于测算值。', '预算方另按月均计算，属于测算值。'):
            self.assertEqual(forecast_delivery.reviewed_forecast_wording(sentence, forecast), sentence)
        self.assertEqual(forecast_delivery.reviewed_forecast_wording(source, None), source)

    def test_checked_monthly_excerpt_survives_the_publication_contract(self):
        from analysis_extension.protocol import validator
        from analysis_extension.render_evidence import conclusion_excerpt
        document = {'version':'free-html-1','title':'预计分配','html':'<p>预计</p>',
                    'contentDigest':'a'*64,'frameKey':'b'*64,'bindings':[],'valueRefs':[],'staticBindingKeys':[],
                    'hasScripts':False,'bindingCount':0,'forecastExcerpt':'10月建议 200.01 元，11月建议 200.00 元。'}
        full = validator()
        schema = full.schema['properties']['freeDocument']
        full.evolve(schema=schema).validate(document)
        self.assertEqual(conclusion_excerpt({'freeDocument':document}), document['forecastExcerpt'])

    def test_frozen_allocation_distinguishes_quota_and_weight_inputs_for_a_method_correction(self):
        from analysis_extension.models import AnalysisError
        from analysis_extension.plan_revisions import record_revisions
        old={'taskId':'split','title':'年度额度按历史分月','kind':'COMPUTATION','operator':'LINEAR','refs':[]}
        new={**old,'operator':'PYTHON','revisionReason':'采用已核验的分月方法','refs':['table']}
        product={'derivedId':'table','inputRefs':['quota','history'],'operator':'PYTHON','pythonRunRef':'run',
                 'calculationValidation':'PASS','allocationEvidence':{'annualScopes':{'member':'scope'},'columns':['month','value'],'annualMembers':1}}
        base={'plan':{'workPlan':[old]},'facts':[{'factId':ref} for ref in ('quota','history')],'derivedValues':[product],
              'pythonRuns':[{'runRef':'run','allocation':{'annualRefs':['quota']}}]}
        target={**deepcopy(base),'plan':{'workPlan':[new]}}
        for targets in ([], ['quota']):
            old['targetRefs']=targets
            revision,=record_revisions(base,target)
            self.assertEqual((revision['targetRefs'],revision['supportingRefs']),(['quota'],['history']))
        old['targetRefs']=['history']
        with self.assertRaises(AnalysisError):
            record_revisions(base,target)
        old.pop('targetRefs')
        base['plan']['workPlan'].append({**old,'taskId':'another'})
        with self.assertRaises(AnalysisError):
            record_revisions(base,target)

    def test_closed_range_can_start_with_empty_monthly_forecasts(self):
        question = '2030年结账到9月末，查经费的全年预计、1—9月实际累计和剩余四季度的预计合计。'
        state = {'request':question,'queryIntent':{'metric':'经费'},'queryCaptureRefs':['locator']}
        annual = row('2030N0001','FORECAST','1200')
        annual['periodAggregation'] = {'method':'SUM','ruleSource':'form/annual'}
        actual = [row(f'2030Y{m:04}','ACTUAL','100') for m in range(1,10)]
        filed = [row(f'2030Y{m:04}','FORECAST',None) for m in range(10,13)]
        locator = receipt([row('2030Y0002','FORECAST',None)])
        captured = {'originalToolName':'execute_budget_query','captureState':'success','result':locator}
        turn = SimpleNamespace(state=state,service=SimpleNamespace(owner='tester',store=SimpleNamespace(get_capture=lambda *args: captured)))
        async def read(turn, target, ref, metric, period, caption, purpose, *, scene='预计数'):
            rows = actual if scene == '实际数' else [annual] if period['start']['type'] == 'YEAR' else filed
            return caption, forecast_delivery.observations(receipt(rows))
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture',side_effect=lambda c:c['result']), \
                patch.object(forecast_delivery,'_read_forecast',side_effect=read) as source:
            asyncio.run(forecast_delivery.prepare_current_closing(turn))
            self.assertEqual(state['closingForecast']['value'],'300')
            asyncio.run(forecast_delivery.prepare_current_closing(turn))
            self.assertEqual(source.await_count,3)
        self.assertIsNone(forecast_delivery.closing_calendar({'request':question+'只查表内已填数。'}))
        self.assertIsNone(forecast_delivery.closing_calendar({'request':question+'无需另行估算。'}))
        self.assertIsNone(forecast_delivery.closing_calendar({'request':question+'实际累计情景取原表。'}))

    def test_month_only_comparison_can_reuse_verified_forecast_for_the_same_coordinate(self):
        from analysis_extension.forecast_delivery import followup
        data={'periods':['2030Y0010','2030Y0011','2030Y0012'],'asOf':'2030Y0009','scope':{'metric':'经费','form':'费用','population':'甲'}}
        state={'mode':'ANALYSIS','queryIntent':{'metric':'经费'},'followupContext':{'mode':'CONTINUE'},
               'selectedContextRefs':['prior'],'businessContexts':[{'contextRef':'prior','kind':'DELIVERED','closingForecast':data}],
               'request':'把10月、11月、12月的已填和建议分别列出。'}
        items=[{'terms':['经费'],'scenario':'预计数','periodRequest':{'kind':'PERIOD','start':{'type':'MONTH','year':2030,'period':m}}}
               for m in (10,11,12)]
        state['comparisonPlan']={'items':items}
        self.assertEqual(followup(state),data)
        state['comparisonPlan']={'items':items,'shared':['《费用》','甲']}
        self.assertEqual(followup(state),data)
        state['comparisonPlan']={'items':items,'shared':['乙']}
        self.assertIsNone(followup(state))
        for patch_item in ({'scenario':'实际数'},{'terms':['车费']},{'dimensions':['其他单位']}):
            state['comparisonPlan']={'items':[{**items[0],**patch_item},*items[1:]]}
            self.assertIsNone(followup(state))

    def test_monthly_forecast_receipts_cannot_establish_an_annual_forecast(self):
        from analysis_extension.models import AnalysisError
        state = {'request':'2030年全年预计是多少？结合1—9月逐月实际，算出四季度预计。'}
        actual = [row(f'2030Y{i:04}', 'ACTUAL', '100') for i in range(1,10)]
        forecast = [row(f'2030Y{i:04}', 'FORECAST', None) for i in range(1,13)]
        annual = row('2030N0001', 'FORECAST', None)
        for value in [*actual, *forecast, annual]:
            value['bindingRef'] = 'expenses'
        artifact = {'facts':[*actual, *forecast]}
        with self.assertRaises(AnalysisError) as error:
            forecast_delivery.verify_closing_sources(state, artifact)
        self.assertEqual(error.exception.details['requiredAnnualPeriod'], '2030N0001')
        forecast_delivery.verify_closing_sources(state, {'facts':[*actual, annual]})
        annual['dimensions']['MD_ORG'] = 'other'
        with self.assertRaises(AnalysisError):
            forecast_delivery.verify_closing_sources(state, {'facts':[*actual, annual]})

    def test_monthly_suggestion_recovers_a_reviewed_comparison_from_its_original_receipts(self):
        annual = row('2030N0001','FORECAST','1200')
        annual['periodAggregation'] = {'method':'SUM','ruleSource':'form/annual'}
        actual = [row(f'2030Y{i:04}','ACTUAL','100') for i in range(1,10)]
        open_months = [row(f'2030Y{i:04}','FORECAST','125' if i == 10 else None) for i in range(10,13)]
        evidence = {'annual':receipt([annual]), 'closed':receipt(actual), 'filed':receipt(open_months),
                    'retry':receipt([*deepcopy(open_months), row('2030Y0010','ACTUALTOTAL',900)])}
        record = {'contextRef':'previous','kind':'DELIVERED','intent':{'metric':'经费'},
                  'executionCaptureRefs':['failed',*evidence]}
        state = {'mode':'ANALYSIS','deliveryMode':'DOCUMENT','queryIntent':{'metric':'经费','scenario':'预计数'},
                 'activeBusinessContextRef':'previous','businessContexts':[record],
                 'request':'10月、11月、12月分别预计多少？把已填的和只能给建议的分开。'}
        def stored(owner, key):
            return {'originalToolName':'execute_budget_query','captureState':'error' if key=='failed' else 'success',
                    'result':evidence.get(key)}
        service = SimpleNamespace(store=SimpleNamespace(get_capture=stored),owner='owner')
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', side_effect=lambda cap: cap['result']):
            def recover(**overrides):
                return asyncio.run(forecast_delivery.followup_material(SimpleNamespace(service=service,state={**state,**overrides})))
            projection = recover()
            self.assertEqual(projection['value'], '300')
            self.assertEqual(projection['filed'], {'2030Y0010':'125'})
            self.assertEqual(forecast_delivery.brief(projection,monthly=True).count('87.50'),2)
            self.assertIsNone(recover(queryIntent={'metric':'其他经费'}))
            self.assertIsNone(recover(queryIntent={'scenario':'预算数'}))
            self.assertIsNone(recover(request='只查10月、11月、12月表内预计，不需要建议。'))
            evidence['retry']['data']['resultSets'][0]['rows'][0]['value'] = '129'
            self.assertIsNone(recover())

    def test_resuming_an_unfinished_close_reads_the_original_cutoff_and_filed_months(self):
        from analysis_extension.models import AnalysisError
        annual = row('2030N0001','FORECAST','1200')
        annual['periodAggregation'] = {'method':'SUM','ruleSource':'form/annual'}
        actuals = [row(f'2030Y{i:04}','ACTUAL','100' if i <= 9 else '400') for i in range(1,12)]
        filed = [row(f'2030Y{i:04}','FORECAST',None) for i in (10,11,12)]
        record = {'contextRef':'prior','kind':'PENDING','intent':{'metric':'经费','population':'u'},
                  'request':'2030年全年预计、1—9月实际累计和剩余四季度的预计合计是多少？',
                  'executionCaptureRefs':['original']}
        state = {'mode':'ANALYSIS','request':'10月、11月、12月分别预计多少？区分已填和建议。',
                 'queryIntent':record['intent'], 'followupContext':{'mode':'CONTINUE'},
                 'selectedContextRefs':['prior'],'businessContexts':[record]}
        cap = {'originalToolName':'execute_budget_query','captureState':'SUCCESS'}
        store = SimpleNamespace(get_capture=lambda owner, ref: cap)
        service = SimpleNamespace(owner='reader', store=store)
        def recover(**changes):
            return asyncio.run(forecast_delivery.followup_material(SimpleNamespace(service=service,state={**state,**changes})))
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', return_value=receipt([annual,*actuals,*filed])):
            result = recover()
            self.assertEqual((result['asOf'],result['actual'],result['value']), ('2030Y0009','900','300'))
            self.assertEqual(result['filed'], {})
            self.assertIsNone(recover(activeBusinessContextRef='prior', selectedContextRefs=[]))
            self.assertIsNone(recover(queryIntent={'metric':'经费','population':'other'}))
            self.assertIsNone(recover(queryIntent={'metric':'材料费'}))
            self.assertIsNone(recover(request='2031年10月、11月、12月分别预计多少？区分已填和建议。'))
        with self.assertRaises(AnalysisError):
            forecast_delivery.verify_closing_sources(state, {'facts':actuals[9:]})
        forecast_delivery.verify_closing_sources({**state,'forecastFollowup':result}, {'facts':[]})

    def test_annual_rule_from_same_cell_and_filed_months_are_retained(self):
        annual = row('2030N0001','FORECAST','1200')
        actual = [row(f'2030Y{i:04}','ACTUAL','100') for i in range(1, 10)]
        future = [row(f'2030Y{i:04}','FORECAST', '125' if i == 10 else None) for i in range(10, 13)]
        rows = {'year':[annual],'closed':actual,'open':future}
        sources = {k:SimpleNamespace(capture_ref=k, selected_receipt=receipt(v)) for k,v in rows.items()}
        plan = {'items':[{'terms':['经费']}] * 3}
        proof = deepcopy(annual)
        proof['periodAggregation'] = {'method':'SUM','ruleSource':'observation/root'}
        service = SimpleNamespace(store=SimpleNamespace(get_capture=lambda *args: {}),owner='owner',
                                  allocation_reader=AsyncMock(return_value={'captureRef':'proof'}))
        turn = SimpleNamespace(service=service,state={'mode':'DIRECT','request':'请算结账后剩余预计','queryIntent':{'metric':'经费'}})
        with patch('analysis_extension.query_comparison.matching_sources', return_value=sources), patch(
                'analysis_extension.adapters.budget_v2.receipt_from_capture', return_value=receipt([proof])):
            forecast = asyncio.run(forecast_delivery.prepare(turn, plan))
            self.assertEqual(forecast['value'], '300')
            self.assertEqual(forecast['filed'], {'2030Y0010':'125'})
            self.assertEqual(asyncio.run(forecast_delivery.prepare(turn, plan)), forecast)
            service.allocation_reader.assert_awaited_once()
            monthly = forecast_delivery.brief(forecast, monthly=True)
            self.assertIn('125.00', monthly)
            self.assertEqual(monthly.count('87.50'), 2)
            turn.state.update(mode='ANALYSIS', deliveryMode='DOCUMENT')
            self.assertIsNone(asyncio.run(forecast_delivery.prepare(turn, plan)))
            quoted = {**plan, 'calculationQuote':'请算结账后剩余预计'}
            self.assertEqual(asyncio.run(forecast_delivery.prepare(turn, quoted)), forecast)
            turn.state.pop('closingForecast')
            rows['closed'][3]['value'] = None
            rows['closed'][3]['valueState'] = 'NO_DATA'
            self.assertIsNone(asyncio.run(forecast_delivery.prepare(turn, quoted)))

    def test_followup_keeps_verified_period_scope(self):
        data = {'scope':{'metric':'经费'},'periods':['2030Y0011','2030Y0012'],'asOf':'2030Y0010'}
        question = '11月、12月分别多少？已填的和建议的分开。'
        ctx = {'contextRef':'prior','kind':'DELIVERED','closingForecast':data}
        state = {'mode':'DIRECT','deliveryMode':'TEXT','followupContext':{'mode':'CONTINUE'},
                 'selectedContextRefs':['prior'],'businessContexts':[ctx],'request':question,
                 'queryIntent':{'metric':'经费'}}
        self.assertEqual(forecast_delivery.followup(state), data)
        for changes in ({'request':question.replace('11月、','')}, {'request':'按合同给建议，已填的11月、12月分别多少？'},
                        {'selectedContextRefs':[]}, {'queryIntent':{'metric':'其他经费'}}):
            self.assertIsNone(forecast_delivery.followup({**state, **changes}))

    def test_history_rule_for_remaining_members_survives_named_settlements(self):
        q = ('将2030年度额度拆到各月。专线从4月起由1条增到2条，'
             '设备费改为半年结算，6月和12月各确认一半。其余项目中的通讯费结合2029年前11个月的实际支出判断。')
        intent = {'plans': [{'id':'guided','method':'GUIDED','userQuote':'结合2029年前11个月的实际支出判断'}],
                  'historyMembers':['通讯费']}
        window = task_allocation_window(q, '2029年前11个月', None, None, intent=intent)
        self.assertEqual(history_bound_members(window,{'a':'专线费','b':'设备费','c':'通讯费'}), ({'c'},set()))

    def test_direct_components_follow_only_the_selected_root(self):
        def fact(ref, member, title):
            return {'factId':ref,'headers':[title],'captureRefs':['c'],'observationId':'o','cellKey':ref,
                    'dimensions':{'fee':member,'DATATIME':'2030N0001'},'dimensionNames':{'fee':title}}
        facts = [fact('root','total','合计'),fact('a','A','甲费'),fact('b','B','乙费'),fact('c','C','孙项')]
        nodes = [{'factRef':'root','dependencies':[{'factRef':'a'},{'factRef':'b'}]},
                 {'factRef':'a','dependencies':[{'factRef':'c'}]}]
        artifact = {'facts':facts,'derivedValues':[{'formulaTrace':{'targetFactRef':'root','structureComplete':True,'nodes':nodes}}]}
        scope = {'captureRef':'c','observationId':'o','cellKeys':['root','a','b','c']}
        chosen = direct_components(artifact, scope)
        self.assertEqual([r['factId'] for r in chosen[1]], ['a','b'])
        self.assertIsNone(direct_components(artifact,{**scope, 'captureRef':'other'}))
        self.assertIsNone(direct_components(artifact,{**scope, 'cellKeys':['a','b']}))

    def test_one_batch_row_can_reuse_the_same_published_cell_structure(self):
        context = {'sourceId': 'service', 'snapshotId': 'snapshot', 'contextId': 'read'}
        root = {**row('2030N0001', 'FORECAST', '90'), 'factId': 'root', 'cellKey': '10:5',
                'captureRefs': ['read'], 'bindingRef': 'task|form', 'context': context}
        child = {**root, 'factId': 'child', 'cellKey': '11:5',
                 'dimensions': {**root['dimensions'], 'fee': 'detail'},
                 'dimensionNames': {'fee': '服务费'}}
        batch = {**root, 'factId': 'queried', 'cellKey': None, 'sourceMeasureCode': 'amount',
                 'measureCode': 'metric1', 'batchId': 'batch', 'columnName': 'metric1',
                 'stepId': 'table', 'rowIndex': 0}
        trace = {'targetFactRef': 'root', 'structureComplete': True,
                 'nodes': [{'factRef': 'root', 'dependencies': [{'factRef': 'child'}]}]}
        selection = {'captureRef': 'read', 'batchId': 'batch', 'stepId': 'table',
                     'columnNames': ['metric1']}
        artifact = {'facts': [root, child, batch], 'derivedValues': [{'formulaTrace': trace}]}
        self.assertEqual(direct_components(artifact, selection)[1], [child])
        for changes in ({'dimensions': {**batch['dimensions'], 'MD_SCENE': 'BUDGET'}},
                        {'bindingRef': 'task|other'}, {'context': {**context, 'snapshotId': 'later'}},
                        {'sourceMeasureCode': 'quantity'}, {'sourceMeasureCode': ''}):
            with self.subTest(changes=changes):
                artifact['facts'] = [root, child, {**batch, **changes}]
                self.assertIsNone(direct_components(artifact, selection))
        artifact['facts'] = [root, child, batch, {**batch, 'rowIndex': 1, 'factId': 'another'}]
        self.assertIsNone(direct_components(artifact, selection))
        self.assertEqual(direct_components(artifact, {**selection, 'rowIndices': [0]})[1], [child])

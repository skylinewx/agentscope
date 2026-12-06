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
             '设备费改为半年结算，6月和12月各确认一半。其余项目结合2029年前11个月的实际支出判断。')
        window = task_allocation_window(q, '2029年前11个月', None, None)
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

from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from analysis_presentation_fixtures import PresentationCase
from analysis_extension.budget_allocation import allocate_periods, period_weights
from analysis_extension.dimension_scopes import inherit, scenario_target_choices
from analysis_extension.models import AnalysisError
from analysis_extension.plan_revisions import delivery_calculation_status
from analysis_extension.review_coverage import validate_coverage
from analysis_extension.turn_completion import TurnCompletion


class MonthlyPlanningTests(TestCase):
    def test_full_year_alias_resolves_only_from_the_quota_coordinate(self):
        from analysis_extension.monthly_plan import annual_period
        rows = [{'dimensions':{'DATATIME':'2031N0001'}},{'dimensions':{'DATATIME':'2031Y0001'}}]
        for term in ('2031', '2031年全年', '2031 年度'):
            self.assertEqual('2031N0001',annual_period(term,rows))
            self.assertIsNone(annual_period(term,rows[1:]))
        self.assertIsNone(annual_period('2031年全年',[*rows,{'dimensions':{'DATATIME':'2031N0002'}}]))

    def test_allocation_dimension_name_resolves_only_in_its_annual_sources(self):
        from analysis_extension.monthly_plan import bind_plan_coordinates
        dims = {'D1':'a', 'D2':'b','DATATIME':'2030N0001'}
        inputs = [{'ref':'quota','dimensions':dims}]
        raw = {'factId':'quota','captureRefs':['c1'],'stepId':'s','dimensions':dims}
        scopes = [{'captureRef':'c1','stepId':'s','dimensionLabels':{'D1':'费用'}},
                  {'captureRef':'c2','stepId':'s','dimensionLabels':{'D2':'费用'}}]
        artifact = {'facts':[raw],'scope':{'sourceScopes':scopes}}
        for basis in ({'annualRefs':['quota']}, {'annualPeriod':'2030N0001'}):
            with self.subTest(basis=basis):
                self.assertEqual('D1', bind_plan_coordinates({**basis,'memberDimension':'费用'}, inputs, artifact)['memberDimension'])
        scopes[0]['dimensionLabels']['D2'] = '费用'
        with self.assertRaises(AnalysisError) as error:
            bind_plan_coordinates({'annualRefs':['quota'],'memberDimension':'费用'}, inputs, artifact)
        self.assertEqual(set(error.exception.details['choices']), {'D1','D2'})
        code = {'annualRefs':['quota'],'memberDimension':'D2'}
        self.assertEqual(code,bind_plan_coordinates(code,inputs,artifact))
        context={'sourceId':'source','snapshotId':'v1','schemaHash':'schema'}
        inputs[0].update(bindingRef='table',context=context)
        scopes[0]['dimensionLabels']={'D1':'费用'}
        raw.update(captureRefs=['form'],bindingRef='table',context=context)
        peer={**raw,'factId':'monthly','captureRefs':['c1'],'dimensions':{**dims,'MD_SCENE':'A'},'dimensionNames':{'MD_SCENE':'已执行'}}
        other = {**peer,'captureRefs':['c2'],'context':{**context,'snapshotId':'v2'},'dimensions':{**dims,'MD_SCENE':'B'}}
        artifact['facts'].extend([peer,other])
        named={'annualRefs':['quota'],'memberDimension':'费用','historyScenario':'已执行'}
        bound = bind_plan_coordinates(named,inputs,artifact)
        self.assertEqual((bound['memberDimension'],bound['historyScenario']),('D1','A'))
        peer['bindingRef']='other'
        with self.assertRaises(AnalysisError):
            bind_plan_coordinates(named,inputs,artifact)
        peer['bindingRef']='table'
        other['context']=context
        with self.assertRaises(AnalysisError) as error:
            bind_plan_coordinates({**named,'memberDimension':'D1'},inputs,artifact)
        self.assertEqual(error.exception.code,'AMBIGUOUS_TABLE_MEMBER')

    def test_plan_precision_comes_from_request_or_enabled_source_and_old_plans_keep_their_precision(self):
        from analysis_extension.allocation_evidence import allocation_places, verified_plan
        from analysis_extension.activation import validate_config
        quota = {'bindingRef':'T|A','sourceMeasureCode':'amount','value':'1234.56',
                 'unit':'元','dimensions':{'org':'上海久其','item':'通讯费'}}
        self.assertEqual(allocation_places([quota], {}), 2)
        self.assertEqual(allocation_places([{**quota,'value':'1200'}], {}), 2)
        self.assertEqual(allocation_places([quota], {'requestedPlaces':0}), 0)
        self.assertEqual(allocation_places([{**quota,'dataPrecision':0}], {}), 2)
        source = {**quota, 'precisionSetting':True, 'dataPrecision':3}
        self.assertEqual(allocation_places([source], {}), 3)
        self.assertEqual(allocation_places([source], {'requestedPlaces':2}), 2)
        with self.assertRaises(AnalysisError):
            allocation_places([source], {'requestedPlaces':4})
        window = {'quote':'2029年全年'}
        old = {'derivedValues':[{'allocationEvidence':{'historyPeriod':window['quote'],'places':0,'precisionPolicy':'archived'}}]}
        self.assertTrue(verified_plan(old, window))
        self.assertFalse(verified_plan(old, {**window,'requestedPlaces':2}))
        self.assertNotIn('allocationPrecision', validate_config({'schemaVersion':1,'allocationPrecision':[{'places':0}]}))
        self.assertEqual(quota['value'], '1234.56')

    def test_only_an_explicit_single_actual_window_can_anchor_monthly_advice_without_a_declaration(self):
        from analysis_extension.allocation_evidence import requested_allocation_history
        history = requested_allocation_history('编2029年月度预算，按2028 年全年的实际支出给一版逐月建议数。')
        self.assertEqual(history['quote'], '2028 年全年')
        self.assertEqual(history['periods'], [f'2028Y{n:04d}' for n in range(1,13)])
        revised = requested_allocation_history('结合2028 年前 9 个月的实际支出，把年度额度拆到各月。')
        self.assertEqual(revised['periods'][-1], '2028Y0009')
        for question in ('查询2028年全年的实际数和2029年预算，按月份对比。',
                         '看2028年全年实际，把支出分解到月份。',
                         '把年度预算分到各月，参考2027年实际和2028年实际。',
                         '把全年额度拆到月份，沿用上一版的预计节奏。'):
            self.assertIsNone(requested_allocation_history(question))

    def test_only_current_operands_of_the_native_scenario_dimension_override_history(self):
        def history(code):
            return [{'draft': {'dimensionHint': '情景', 'selector': {'type': 'VALUES', 'members': ['滚动预测']}},
                     'bindings': [{'dimCode': code, 'valueDomain': 'SCENE'}]}]
        def choices(code, phrase, question, quote=''):
            draft = {'targets': [{'id': 'a', 'businessPhrases': [{'text': phrase, 'sourceText': quote}]}]}
            return scenario_target_choices(history(code), draft, question)
        self.assertTrue(choices('MD_SCENE', '滚动预测', '查滚动预测'))
        self.assertFalse(choices('MD_PRODUCT', '滚动预测', '查滚动预测'))
        self.assertFalse(choices('MD_SCENE', '实际发生额', '查实际发生额'))
        self.assertFalse(choices('MD_SCENE', '实际值', '沿用本月', '历史实际'))

    def test_period_quotes_keep_original_spacing_and_exact_range(self):
        from analysis_extension.query_comparison import _period_quote
        question = '列出 2026 年 1—11 月的预算与实际'
        self.assertEqual(_period_quote('2026年1—11月', question), '2026 年 1—11 月')
        self.assertIsNone(_period_quote('2026年1—12月', question))
        self.assertIsNone(_period_quote('26年', '1926年的记录'))
        self.assertEqual(_period_quote('26年', '按2026 年度查询'), '2026 年度')

    def test_absolute_month_range_compiles_only_the_literal_scope(self):
        from analysis_extension.budget_period_selection import literal_month_range
        from analysis_extension.query_comparison import make_plan, requests
        caption = '2028年2—7月'
        question = '比较 2028 年 2—7 月的收入和成本'
        expected = {'kind':'RANGE','start':{'year':2028,'type':'MONTH','period':2},
                    'end':{'year':2028,'type':'MONTH','period':7}}
        self.assertEqual(literal_month_range(caption,question), expected)
        for q in ('比较2028年2—8月', '截至2028年2—7月', '2028年2—7月的累计值', '2028年2—17月'):
            self.assertIsNone(literal_month_range(caption,q))
        turn = SimpleNamespace(state={'request':question})
        plan = make_plan(turn, {'items':[{'terms':[term],'periodText':caption} for term in ('收入','成本')]})
        self.assertEqual([req['scope']['periodRequest'] for _,req in requests(plan)], [expected])

    def test_late_restriction_requires_current_user_evidence_and_never_relaxes_a_user_lock(self):
        from analysis_extension.execution_policy import install
        state = {'mode':'ANALYSIS','request':'先查额度，计算时不要重新取数。'}
        for policy in ({'sourceQueries':False}, {'sourceQueries':False,'userQuote':'其他轮次'}):
            with self.assertRaises(AnalysisError):
                install(state,policy)
            self.assertNotIn('executionPolicy',state)
        install(state,{'sourceQueries':False,'userQuote':'计算时不要重新取数'})
        self.assertEqual(state['executionPolicy'],{'sourceQueries':False})
        with self.assertRaises(AnalysisError):
            install(state,{'sourceQueries':True})

    def test_partial_scope_cannot_remove_another_targets_ambiguity(self):
        history = [{'draft': {'dimensionHint': '渠道', 'sourceText': name, 'selector': {'type':'VALUES', 'members':[name]}},
                    'bindings': [{'dimCode':'CHANNEL'}], 'ambiguousScope':True, 'appliesToAllTargets':True} for name in ('直营','代理')]
        turn = SimpleNamespace(state={'inheritedDimensionScopes': deepcopy(history)})
        def scope(target, name):
            return {'id': target, 'dimensionHint':'渠道', 'targetIds':[target], 'sourceText':name, 'selector':{'type':'VALUES','members':[name]}}
        draft = {'targets':[{'id':'a'}, {'id':'b'}], 'dimensionScopes':[scope('a','直营')]}
        with self.assertRaises(AnalysisError) as ex:
            inherit(turn, {'question':'比较直营和代理','intentDraft':deepcopy(draft)})
        self.assertEqual(ex.exception.details['targetIds'], ['b'])
        draft['dimensionScopes'].append(scope('b','代理'))
        query = inherit(turn, {'question':'比较直营和代理','intentDraft':deepcopy(draft)})
        self.assertEqual(query['intentDraft'], draft)
        self.assertEqual(turn.state['inheritedDimensionScopes'], history)

    def test_rounding_closes_and_respects_fixed_values_and_locked_unit_prices(self):
        for total in ['20.00', '-20.00']:
            amounts = allocate_periods(total, {str(i):1 if i < 4 else 2 for i in range(1,13)})
            self.assertEqual(sum(amounts.values()), Decimal(total))
        costs = allocate_periods('1.01', {'a':1, 'b':1, 'c':0}, fixed={'c':'0.02'})
        self.assertEqual(sum(costs.values()), Decimal('1.01'))
        self.assertEqual(costs['c'], Decimal('.02'))
        self.assertEqual(allocate_periods('1.01',{'a':1,'b':0}), {'a':Decimal('1.01'),'b':0})
        for weights, kwargs in [({'a':0}, {}), ({'a':1,'b':2}, {'unit_price':'0.30'}), ({'a':None}, {})]:
            with self.assertRaises(ValueError):
                allocate_periods('1.01',weights,**kwargs)

    def test_weights_retain_source_zero_and_reject_other_members_or_unread_months(self):
        records = [{'ref':p, 'dimensions': {'ITEM':m,'DATATIME':p}, 'valueState':'PRESENT','value':v}
                   for m,p,v in [('x','1','0'),('x','2','2.00'),('y','1','9')]]
        self.assertEqual(period_weights(records,'ITEM','x',['1','2']), {'1':Decimal(0),'2':Decimal(2)})
        for rows in (records[:1], [*records, {**records[0], 'ref':'another-table'}],
                     [records[0],{**records[1], 'value':None,'valueState':'NO_VALUE'}]):
            with self.assertRaises(ValueError):
                period_weights(rows,'ITEM','x',['1','2'])

    def test_report_status_follows_selected_outputs_and_transitive_dependencies(self):
        artifact = {'plan':{}, 'freeDocument':{'valueRefs':['derived_report']}, 'derivedValues':[
            {'derivedId':'derived_rejected','calculationValidation':'BLOCKED'},
            {'derivedId':'derived_report','calculationValidation':'PASS','inputRefs':['fact1']}]}
        self.assertEqual(delivery_calculation_status(artifact), 'PASS')
        artifact['derivedValues'][1]['inputRefs'].append('derived_rejected')
        self.assertEqual(delivery_calculation_status(artifact), 'BLOCKED')

    def test_objective_number_can_only_be_restored_from_unambiguous_formula_evidence(self):
        material = {'derived':[{'derivedId':'result'}], 'objectiveCoverage':[{'number':1,'capability':'DATA_COMPOSITION','formulaRefs':['result']}]}
        verdict = {'coverage':[{'status':'COVERED','evidenceRefs':['result'],'requirement':'解释构成'}]}
        validate_coverage(verdict, material)
        self.assertEqual(verdict['coverage'][0]['objective'], 1)
        material['objectiveCoverage'].append({**material['objectiveCoverage'][0], 'number':2})
        verdict['coverage'][0].pop('objective')
        with self.assertRaises(AnalysisError):
            validate_coverage(verdict, material)


class AnalysisDeclarationTests(PresentationCase):
    async def test_registered_monthly_plan_keeps_its_calculation_when_mode_is_direct(self):
        question = '用服务费2025年全年的实际分配2027年预算，给出逐月建议。'
        self.service.turn = turn = TurnCompletion(self.service, {'turnKey':'new-plan','request':question})
        intent = {'plans':[{'id':'monthly','method':'HISTORY_SHARE','userQuote':'用服务费2025年全年的实际分配2027年预算'}]}
        declared = await self.service.task(mode='DIRECT',delivery='TEXT',historyPeriod='2025年全年',
                                           allocationIntent=intent)
        self.assertEqual((declared['mode'], declared['delivery']), ('ANALYSIS','DOCUMENT'))
        self.assertEqual(turn.state['allocationHistory']['plans'], intent['plans'])
        self.assertEqual(turn.check()['status'], 'INCOMPLETE')
        self.service.turn = TurnCompletion(self.service, {'turnKey':'existing-months','request':'查看已经编好的各月预算。'})
        actual = await self.service.task(mode='DIRECT', delivery='TEXT')
        self.assertEqual((actual['mode'], actual['delivery']), ('DIRECT','TEXT'))
        self.assertNotIn('allocationHistory', self.service.turn.state)

    async def test_incompatible_direct_targets_do_not_silently_request_a_new_plan(self):
        question = '看上次的服务费月表。'
        self.service.turn = TurnCompletion(self.service, {'turnKey':'look-up','request':question})
        for conflict in ({'queryTargets':['stored']}, {'executionPolicy':{'computations':False}}):
            with self.subTest(conflict=conflict), self.assertRaises(AnalysisError) as error:
                await self.service.task(mode='DIRECT',allocationIntent={'plans':[{'id':'proposal','method':'GUIDED',
                                            'userQuote':question}]}, **conflict)
            self.assertEqual(error.exception.code, 'ALLOCATION_INTENT')
            self.assertFalse(error.exception.details['requiresSourceQuery'])
        self.assertNotIn('allocationHistory', self.service.turn.state)

    async def test_redeclaring_an_analysis_does_not_drop_the_original_monthly_budget_basis(self):
        request = '想编2029年的月度预算。按2028年全年的实际节奏给我一版逐月建议数。'
        self.service.turn = turn = TurnCompletion(self.service, {'turnKey':'with-history', 'request':request})
        first = await self.service.task(mode='ANALYSIS',goal='编制年度分月建议')
        self.assertEqual(first['allocationBasis']['historyMonthCount'], 12)
        self.assertEqual(first['allocationBasis']['calculation']['parameter'], 'monthlyPlan')
        again = await self.service.task(mode='ANALYSIS',goal='先读取年度额度')
        self.assertEqual(again['allocationBasis']['historyPeriod'], '2028年全年')

    async def test_invalid_read_cannot_downgrade_analysis_and_corrected_reads_keep_the_goal(self):
        request = '分别查询一月和二月的用量，编制月度建议'
        self.service.turn = turn = TurnCompletion(self.service, {'turnKey':'monthly', 'request':request})
        with self.assertRaises(AnalysisError):
            await self.service.task(mode='ANALYSIS', comparison={'items':[{'terms':['用量']},{'sameAs':3}]})
        self.assertEqual(turn.check()['status'], 'INCOMPLETE')
        with self.assertRaises(AnalysisError) as ex:
            await self.service.task(mode='DIRECT', queryTargets=['t1'])
        self.assertEqual(ex.exception.code, 'TASK_DOWNGRADE')
        with patch('analysis_extension.query_comparison.execute', new=AsyncMock(return_value='就绪')):
            result = await self.service.task(mode='ANALYSIS', comparison={'items':[{'terms':['一月']},{'terms':['二月']}]})
        self.assertEqual(result['mode'], 'ANALYSIS')
        self.assertEqual(turn.state['deliveryMode'], 'DOCUMENT')
        self.assertNotIn('queryTargets', turn.state)
        self.assertNotIn('pendingAnalysisDeclaration', turn.state)

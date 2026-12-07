from copy import deepcopy
from decimal import Decimal, Inexact, localcontext
from unittest import TestCase

from analysis_extension.allocation_evidence import task_allocation_window, verified_plan, verify_allocation
from analysis_extension.empty_sources import monthly_empty_reads
from analysis_extension.free_document import compile_document
from analysis_extension.formulas import Expression
from analysis_extension.models import AnalysisError
from analysis_extension.monthly_plan import compile_plan, history_retry_plan
from analysis_extension.period_trends import trend_catalog
from analysis_extension.prepared_inputs import usable_input
from analysis_extension.python_products import products
from analysis_extension.python_program import evaluate


class AllocationHistoryTest(TestCase):
    def test_visible_history_values_and_totals_use_source_units_and_periods(self):
        from analysis_extension.allocation_history_display import missing_history_tables
        from analysis_extension.report_markdown import parser
        grid = {'periods':['2031Y0001','2031Y0002'],'planRef':'plan',
                'columns':[('话费','元',[Decimal('30'),Decimal('150')])]}
        report = '### 2031年实际\n\n|月份|话费（元）|\n|---|---:|\n|1月|30|\n|2月|150|\n|期间合计|180|'
        check = lambda s: missing_history_tables([grid], parser().render(s))
        self.assertEqual(check(report), [])
        self.assertTrue(check(report.replace('|2月|150|\n','').replace('180','30')))
        self.assertTrue(check(report.replace('2031年实际','2030年实际')))
        for bad in (report.replace('|1月|30|','|1月|300|'), report.replace('180','1,800')):
            with self.assertRaises(AnalysisError) as error:
                check(report+'\n\n'+bad)
            self.assertFalse(error.exception.details['requiresSourceQuery'])
        converted = report.replace('话费（元）','话费（万元）').replace('|30|','|0.003|').replace('|150|','|0.015|').replace('|180|','|0.018|')
        self.assertEqual(check(converted), [])
        self.assertIn('话费（万元）', missing_history_tables([grid], '', '请按万元列示，保留三位小数')[0])

    def test_historical_tables_with_the_same_expense_keep_their_organisation(self):
        from analysis_extension.allocation_history_display import missing_history_tables
        from analysis_extension.report_markdown import parser
        common = {'periods': ['2031Y0001'], 'planRef': 'plan'}
        first = {**common, 'columns': [('话费', '元', [Decimal(30)])],
                 'scope': {'MD_ORG': ('ORG-1', '示例单位')}}
        second = {**common, 'columns': [('话费', '元', [Decimal(90)])],
                  'scope': {'MD_ORG': ('ORG-10', '示例单位二部')}}
        added = missing_history_tables([first, second], '')
        render = parser().render
        self.assertEqual(len(added), 2)
        self.assertEqual(missing_history_tables([first, second], render('\n\n'.join(added))), [])
        self.assertEqual(missing_history_tables([first, second], render(added[1])), [added[0]])
        other = added[1].replace('（示例单位二部）', '（编制单位：另一家单位）')
        self.assertEqual(len(missing_history_tables([first], render(other))), 1)
        with self.assertRaises(AnalysisError):
            missing_history_tables([first, second], render(added[1].replace('90', '900')))

    def test_named_history_reads_keep_the_total_separate_from_each_member_filter(self):
        from copy import deepcopy
        from analysis_extension.condition_context import bind_allocation_scenario
        from analysis_extension.allocation_material import member_draft
        question = '甲部门《管理费》将2030年通信费预算按话费、专线费各自2029年全年实际占比分月。'
        window = {'quotaYear':'2030','periods':[f'2029Y{i:04}' for i in range(1,13)],
                  'quote':'2029年全年','requiredMethod':'HISTORY_SHARE','requestedMembers':['话费','专线费']}
        state = {'mode':'ANALYSIS','request':question,'allocationHistory':window,
                 'queryIntent':{'metric':'通信费','form':'管理费','population':'甲部门'}}
        period = {'kind':'RANGE','start':{'type':'MONTH','year':2029,'period':1},
                  'end':{'type':'MONTH','year':2029,'period':12}}
        draft = member_draft(window['requestedMembers'],window['quote'],'实际','甲部门')
        draft['sharedConditions'].append({'text':'通信费'})
        original = {'scope':{'formNames':['管理费'],'periodRequest':period},'intentDraft':draft}
        read = deepcopy(original)
        bind_allocation_scenario(state,read)
        updated = read['intentDraft']
        self.assertEqual([t['businessPhrases'][0]['text'] for t in updated['targets']], ['话费','专线费','通信费'])
        self.assertEqual([c['text'] for c in updated['sharedConditions']],['实际'])
        self.assertEqual(updated['dimensionScopes'][0]['targetIds'],[t['id'] for t in updated['targets']])
        self.assertEqual(updated['targets'][-1]['periodText'],window['quote'])
        again = deepcopy(read)
        bind_allocation_scenario(state,again)
        self.assertEqual(read,again)
        for change in ('oneMember','differentFilter','differentMonths','facts','differentForm'):
            with self.subTest(change=change):
                other = deepcopy(original)
                if change=='oneMember': other['intentDraft']['targets'].pop()
                if change=='differentFilter': other['intentDraft']['dimensionScopes'][0]['targetIds'].pop()
                if change=='differentMonths': other['scope']['periodRequest']['end']['period'] = 3
                if change=='facts': other['basis'] = {'kind':'FACTS','sourceRef':'fixed'}
                if change=='differentForm': other['scope']['formNames'] = ['销售费']
                before = deepcopy(other)
                bind_allocation_scenario(state,other)
                self.assertEqual(before,other)

    def test_only_missing_member_month_is_queried_and_empty_receipt_is_reused(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, patch
        from analysis_extension.allocation_material import actual_inputs
        ctx = {'sourceId':'s', 'snapshotId':'v'}
        def row(member, period, scene, cap):
            return {'factId':member + period, 'dimensions':{'cost':member,'DATATIME':period,'MD_SCENE':scene,'MD_ORG':'U'},
                    'bindingRef':'binding','measureCode':'AMT','dimensionNames':{'MD_ORG':'U 单位'},
                    'valueState':'PRESENT','value':'120','context':ctx,'taskName':'预算任务','formName':'费用表',
                    'captureRefs':[cap],'stepId':'s','observationId':'form','cellKey':member+period}
        months = self.months[:2]
        quotas = [row(m, '2027N0001','BUDGET','annual') for m in ('A','B')]
        old = [row(m,p,'ACTUAL','read') for m in ('A','B') for p in months]
        old[1].update(valueState='NO_DATA',value=None)
        absent = old.pop()
        absent['captureRefs'] = ['gap']
        caps = {k: {'captureRef':k,'originalToolName':'execute_budget_query','captureState':'success',
                    'response':{},'resourceId':'same'} for k in ('annual','read','gap','failed')}
        caps['failed']['captureState'] = 'error'
        service = MagicMock()
        service.turn = SimpleNamespace(state={'queryCaptureRefs':['failed','read'], 'request':'按实际占比分月'})
        service.store.get_capture.side_effect = lambda _, r: caps[r]
        service.sources.for_capture.return_value.raw_receipt.return_value = {'status':'SUCCEEDED','context':ctx}
        service.sources.catalog.side_effect = lambda c, _: {'read':old,'gap':[absent]}[c['captureRef']]
        service.allocation_reader = AsyncMock(return_value=caps['gap'])
        with patch('analysis_extension.source_views.register_selections',
                   side_effect=lambda turn, rows:[{'sourceRef':r['captureRef']} for r in rows]):
            result = asyncio.run(actual_inputs(service,quotas,{'A':'电话','B':'宽带'},
                                              {'periods':months,'quote':'历史两个月'},'cost','ACTUAL'))
        self.assertEqual(result['actualCount'],4)
        service.allocation_reader.assert_awaited_once()
        _, _, _, request = service.allocation_reader.await_args.args
        self.assertEqual([t['businessPhrases'][0]['text'] for t in request['intentDraft']['targets']], ['宽带'])
        self.assertEqual(request['scope']['periodRequest']['start'], request['scope']['periodRequest']['end'])

    def test_verified_revision_with_missing_comparison_has_its_own_delivery_status(self):
        from types import SimpleNamespace
        from analysis_extension.allocation_display import require_proposal_source
        plain = {k:v for k,v in self.window.items() if k != 'requiredMethod'}
        rows = self.facts({'电话费':[1]*12})
        _, tables, proof = self.calculate(rows,[{'member':'电话费','weights':[1]*12}],plain)
        table = {**tables[0],'allocationEvidence':proof}
        artifact = {'derivedValues':[table]}
        requested = {**plain,'comparisonHistoryPeriod':'2024年全年'}
        service = SimpleNamespace(turn=SimpleNamespace(state={}))
        with self.assertRaises(AnalysisError) as missing:
            require_proposal_source(service,artifact,requested,'/document')
        self.assertEqual(missing.exception.details['requiredInput'],'COMPARISON_BASELINE')
        require_proposal_source(service, {**artifact,'partialReason':'对照月表缺失',
                                         'unresolvedItems':[{'reason':'对照月表缺失'}]},requested,'/document')

    def test_named_plan_selects_only_requested_members_at_one_business_coordinate(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from analysis_extension.allocation_material import named_operand_selections

        dim = 'EXPENSE'
        months = ['2025Y0001', '2025Y0002']
        window = {'quotaYear':'2027', 'periods':months, 'requiredMethod':'HISTORY_SHARE',
                  'requestedMembers':['服务费','专线费']}
        service = SimpleNamespace(turn=SimpleNamespace(state={'allocationHistory':window}), sources=Mock())
        captures = {'cap1':{'ref':'cap1'}, 'cap2':{'ref':'cap2'}}
        records = {}
        for cap, periods, scene in [('cap1', ['2027N0001'], 'BUDGET'), ('cap2', months, 'ACTUAL')]:
            rows = []
            for period in periods:
                for member, label in [('root','合计'), ('a','服务费'), ('b','专线费')]:
                    index = len(rows)
                    rows.append({'factId':f'{cap}:{index}', 'captureRef':cap, 'stepId':'s', 'batchId':cap,
                                 'rowIndex':index, 'columnName':'AMT', 'bindingRef':'form', 'measureCode':'AMT',
                                 'context':{'sourceId':'src','snapshotId':'rev'},
                                 'dimensions':{dim:member,'MD_ORG':'01','MD_SCENE':scene,'DATATIME':period},
                                 'dimensionNames':{dim:label}, 'unit':'元','valueState':'PRESENT','value':'20'})
            records[cap] = rows
        service.sources.for_capture.return_value.adapter_id = 'budget-v2'
        service.sources.catalog.side_effect = lambda cap, _: records[cap['ref']]
        receipt = {'status':'SUCCEEDED','data':{'complete':True}}
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', return_value=receipt), \
             patch('analysis_extension.prepared_inputs.prepared_forms', return_value=[]):
            def select():
                return named_operand_selections(service, captures, {'memberDimension':dim})
            self.assertEqual([(s['role'],s['rowIndices']) for s in select()],
                             [('PRIMARY',[1,2]),('REFERENCE',[1,2,4,5])])
            records['cap2'][-1].update(value=None, valueState='NO_DATA')
            self.assertIsNotNone(select())
            records['cap2'][-1]['unit'] = '万元'
            self.assertIsNone(select())
            records['cap2'].pop()
            self.assertIsNone(select())

    def test_recovery_query_arguments_keep_the_native_proofs_only_in_the_host(self):
        from analysis_extension.allocation_material import history_request, named_plan_requests
        from analysis_extension.query_contract import model_arguments
        unit = {'dimensions':{'MD_ORG':'A1'},'dimensionNames':{'MD_ORG':'甲部门'},
                'taskName':'年度','formName':'费用','context':{'sourceId':'s','snapshotId':'v'}}
        _,native=history_request([unit], ['业务费'], self.window)
        exposed=model_arguments(native)
        scope,=exposed['intentDraft']['dimensionScopes']
        self.assertEqual(scope['selector']['members'], ['甲部门'])
        self.assertEqual(exposed['scope'], native['scope'])
        self.assertEqual(exposed['intentDraft']['targets'][0]['businessPhrases'], [{'text':'业务费'}])
        self.assertNotIn('sourceText',scope)
        self.assertNotIn('purpose',exposed)
        self.assertNotIn('question',exposed)
        self.assertEqual(native['intentDraft']['dimensionScopes'][0]['sourceText'], '甲部门')
        ask='甲部门《费用》两项业务费和服务费，查2027年额度，按2025年全年实际分月。'
        plans=named_plan_requests(ask,{**self.window,'quotaYear':'2027','requestedMembers':['业务费','服务费']},{'population':'甲部门'})
        self.assertEqual(len(plans),2)
        for plan in plans:
            self.assertEqual(plan['contractVersion'],'2.0')
            self.assertEqual(plan,model_arguments(plan))

    def test_named_monthly_operands_distinguish_the_aggregate_from_its_member_list(self):
        from analysis_extension.allocation_material import named_plan_requests
        question = '甲单位《费用》2027 年联络费月度预算，这两项分别为业务费、服务费，按2025年全年实际分月。'
        window = {**self.window, 'quotaYear': '2027', 'requestedMembers': ['业务费', '服务费']}
        for composite in ('业务费、服务费', '服务费， 业务费'):
            with self.subTest(composite=composite), self.assertRaises(AnalysisError) as error:
                named_plan_requests(question, window, {'metric': composite})
            self.assertEqual(error.exception.code, 'ALLOCATION_SUBJECT_IS_MEMBER_LIST')
        for intent, expected in (({}, ['业务费', '服务费']),
                                 ({'metric':'联络费'}, ['联络费', '业务费', '服务费']),
                                 ({'metric':'服务费'}, ['业务费', '服务费'])):
            annual, actual = named_plan_requests(question, window, intent)
            for request in (annual, actual):
                self.assertEqual([t['businessPhrases'][0]['text'] for t in request['intentDraft']['targets']], expected)
            self.assertEqual(window['requestedMembers'], ['业务费','服务费'])

    def test_qualified_fee_uses_only_the_confirmed_member_for_the_quota_lookup(self):
        from analysis_extension.allocation_material import allocation_query_intent, named_plan_requests
        ask = '为甲单位编2028年月度预算。先查服务费各分项的年度额度，再按2027年实际拆分。'
        window = {'quote': '2027年', 'quotaYear': '2028', 'componentQuotas': True}
        intent = {'metric': '费用明细-服务费', 'population': '甲单位'}
        binding = {'dimCode': 'COST', 'valueDomain': 'COST', 'condition': {'values': ['A']}}
        scope = {'conditionId': 'id', 'confirmedSource': {'executionId': 'receipt'}, 'bindings': [binding],
                 'draft': {'dimensionHint': '费用明细', 'selector': {'type': 'VALUES', 'members': ['服务费']}}}
        state = {'request': ask, 'queryIntent': intent, 'inheritedDimensionScopes': [scope]}
        [request] = named_plan_requests(ask, window, allocation_query_intent(state))
        self.assertEqual(request['intentDraft']['targets'][0]['businessPhrases'], [{'text': '服务费'}])
        self.assertEqual(request['scope']['periodRequest']['start'], {'type':'YEAR', 'year':2028})
        self.assertEqual(state['queryIntent'], intent)
        other_code = {**binding, 'condition': {'values':['B']}}
        for different in ([], [{**scope, 'ambiguousScope': True}], [{**scope, 'confirmedSource': {}}],
                          [{**scope, 'bindings':[binding, other_code]}],
                          [{**scope, 'draft':{**scope['draft'], 'targetIds':['other']}}]):
            self.assertEqual(allocation_query_intent({**state, 'inheritedDimensionScopes': different}), intent)
        self.assertEqual(allocation_query_intent({**state, 'request':'选择费用明细-服务费'}), intent)

    def test_empty_months_locate_the_annual_read_only_for_one_source_coordinate(self):
        from analysis_extension.allocation_material import _quota_parent_locator
        def row(period, state, org='甲', scene='BUDGET'):
            return {'factId': period, 'valueState': state, 'context':{'sourceId':'s','snapshotId':'v'},
                    'formName':'费用明细', 'bindingRef':'form', 'measureCode':'amount',
                    'dimensions':{'MD_ORG':org, 'COST':'A', 'MD_SCENE':scene, 'DATATIME':period},
                    'dimensionNames':{'COST':'服务费','MD_ORG':org}}
        months = [row(f'2028Y{m:04}', 'NO_DATA') for m in range(1,13)]
        annual = row('2028N0001', 'PRESENT')
        self.assertIs(_quota_parent_locator(months, '服务费','2028'), months[0])
        self.assertIs(_quota_parent_locator([*months, annual], '服务费','2028'), annual)
        self.assertIsNone(_quota_parent_locator([*months, row('2028N0001','NO_DATA')], '服务费','2028'))
        self.assertIsNone(_quota_parent_locator([*months, row('2028Y0002','PRESENT','乙')], '服务费','2028'))
        self.assertIsNone(_quota_parent_locator([row('2028Y0001','PRESENT',scene='ACTUAL')], '服务费','2028'))
        self.assertIsNone(_quota_parent_locator(months, '服务费','2027'))

    def test_annual_grid_matches_both_outer_form_dimensions_and_the_cells_own_period(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock, patch
        from analysis_extension.allocation_material import current_quota_inputs
        outer = {'MD_ORG':'A','MD_MGRVER':'REPORT','DATATIME':'2028N0001'}
        inner = {'COST':'S','MD_SCENE':'BUDGET','DATATIME':'2028N0001'}
        source = {'sourceId':'source','snapshotId':'snapshot'}
        month = {'factId':'month','bindingRef':'form','measureCode':'AMOUNT','context':source,'captureRef':'old',
                 'formName':'管理费','taskName':'预算','valueState':'NO_DATA',
                 'dimensions':{**outer,**inner,'DATATIME':'2028Y0001'}, 'dimensionNames':{'COST':'服务费','MD_ORG':'甲单位'}}
        grid = {**month, 'factId':'year','cellKey':'E1','stepId':'step','observationId':'obs','valueState':'PRESENT',
                'dimensions':inner, 'effectiveDimensions':outer}
        receipt = {'status':'SUCCEEDED','data':{'complete':True},'context':source}
        form = {'runtime':{'observation':{'observationId':'obs'}},'formulaGraph':{'complete':True,'targetKeys':['E1','F1']}}
        window = {'quote':'2027年','periods':['2027Y0001'],'quotaYear':'2028','componentQuotas':True}
        for org, matches in (('A', True), ('B', False)):
            with self.subTest(org=org):
                cells = [{**grid, 'effectiveDimensions':{**outer,'MD_ORG':org}},
                         {**grid, 'cellKey':'F1','dimensions':{**inner,'DATATIME':'2028Y0001'}}]
                turn = SimpleNamespace(state={'queryIntent':{'metric':'服务费','population':'甲单位'}})
                service = SimpleNamespace(turn=turn,owner='test',store=Mock(),sources=Mock(),allocation_reader=AsyncMock())
                service.sources.catalog.return_value=cells
                with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', return_value=receipt), \
                     patch('analysis_extension.adapters.budget_v2.form_rows', return_value=[('step',form)]), \
                     patch('analysis_extension.formulas.trace_formula') as trace:
                    trace.return_value={'structureComplete':False}
                    asyncio.run(current_quota_inputs(service,{'facts':[month]},window))
                if matches:
                    trace.assert_called_once()
                    self.assertEqual(trace.call_args.args[1], 'year')
                    self.assertEqual(trace.call_args.args[0][0]['dimensions'], {**outer,**inner})
                else:
                    trace.assert_not_called()

    def test_unnamed_quota_components_start_with_annual_parent_without_guessing_members(self):
        from analysis_extension.allocation_material import named_plan_requests
        from analysis_extension.query_contract import model_arguments
        ask = '给甲单位编2028年月度预算。先查服务费各分项的年度额度，再按2027年实际拆分。'
        window = {'quote': '2027年', 'quotaYear': '2028', 'componentQuotas': True}
        intent = {'metric': '服务费', 'population': '甲单位'}
        [plan] = named_plan_requests(ask, window, intent)
        self.assertEqual(plan, model_arguments(plan))
        self.assertEqual(plan['scope']['periodRequest'], {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'year': 2028}})
        self.assertEqual(plan['groupBy'], [])
        self.assertEqual(plan['intentDraft']['targets'][0]['businessPhrases'], [{'text': '服务费'}])
        self.assertEqual(plan['intentDraft']['sharedConditions'], [{'text': '预算'}])
        self.assertEqual(plan['intentDraft']['dimensionScopes'][0]['selector']['members'], ['甲单位'])
        self.assertEqual(named_plan_requests(ask, {**window, 'componentQuotas': False}, intent), [])
        self.assertEqual(named_plan_requests(ask, window, {'metric': '其他费用'}), [])

    def test_missing_guided_quotas_offer_only_the_selected_matching_published_baseline(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock, patch
        from analysis_extension.allocation_material import revision_quota_inputs
        from analysis_extension.allocation_evidence import declared_months
        ask='再给我一版月度建议，其余项目参考2026年前8个月实际，沿用原年度额度。'
        window=declared_months('2026年前8个月',ask)
        baseline={'analysisRef':'previous:2','outputRef':'monthly'}
        spec={'method':'GUIDED','members':['a','b'],'annualPeriod':'2027N0001','annualScenario':'BUDGET',
              'memberDimension':'EXPENSE','historyScenario':'ACTUAL','baseline':baseline}
        adopted=[{'sourceRef':'total-only','role':'PRIMARY'}]
        state={'request':ask,'allocationBaselines':[baseline],'allocationHistory':window,'adoptedInputs':adopted}
        service=SimpleNamespace(turn=SimpleNamespace(state=state),store=Mock(),owner='owner')
        prior={'publicationState':'PUBLISHED','derivedValues':[{'derivedId':'monthly','allocationEvidence':{'annualScopes':{'a':'one','b':'two'}}}]}
        service.store.get_analysis.return_value=prior
        offered={'subjectSources':[{'sourceRef':'new-quotas','role':'PRIMARY'}]}
        plan={'guidedPlan':spec,'members':{'a':'费用甲','b':'费用乙'}}
        with patch('analysis_extension.allocation_evidence.history_plan_reference', return_value=plan), patch(
                'analysis_extension.allocation_material.prepare_revision',new=AsyncMock(return_value=offered)) as prepare:
            self.assertEqual(asyncio.run(revision_quota_inputs(service,spec,window)),offered)
            prepare.assert_awaited_once_with(service,plan,window,offer_only=True)
            for change in ({'members':['a']},{'annualPeriod':'2028N0001'},{'baseline':{'analysisRef':'other'}}):
                self.assertIsNone(asyncio.run(revision_quota_inputs(service,{**spec,**change},window)))
            self.assertIsNone(asyncio.run(revision_quota_inputs(service,spec,self.window)))
            prior['publicationState']='DRAFT'
            self.assertIsNone(asyncio.run(revision_quota_inputs(service,spec,window)))
            self.assertEqual(prepare.await_count,1)
        self.assertEqual(state['adoptedInputs'],adopted)

    def test_independent_equal_revision_preserves_the_historical_plan(self):
        from analysis_extension.allocation_evidence import declared_months
        from analysis_extension.input_state import _current_report
        prior = declared_months('2024年全年', '2024年全年')
        question = '同一个年度额度再给一版业务建议，按每月等额发生分摊。保留上一版，比较两个方案。'
        chosen = task_allocation_window(question, None, None, prior)
        self.assertTrue(chosen['guidedEqual'])
        self.assertEqual(chosen['periods'], prior['periods'])
        specific = question.replace('按每月等额发生分摊', '宽带费按每月等额发生分摊，其余按各自合同')
        self.assertFalse(task_allocation_window(specific, None, None, prior).get('guidedEqual'))
        state = {'mode':'ANALYSIS','allocationBaselines':[{'analysisRef':'published'}],
                 'businessContexts':[{'contextRef':'chosen','analysisRef':'published'}],
                 'selectedContextRefs':['chosen']}
        self.assertTrue(_current_report(state, 'published'))
        self.assertFalse(_current_report({**state,'selectedContextRefs':[]}, 'published'))
        self.assertFalse(_current_report({**state,'allocationBaselines':[]}, 'published'))

    def test_revising_a_monthly_table_preserves_its_new_actual_window_when_redeclared(self):
        from analysis_extension.allocation_evidence import declared_months, requested_allocation_history
        prior = declared_months('2024年全年', '2024年全年')
        question = ('编制第二版月表，仍用各分项的年度额度。其余项目参考各自2025年前8个月实绩，'
                    '对照历史版说明变动。')
        current = task_allocation_window(question, None, None, prior)
        self.assertEqual(current['periods'], [f'2025Y{m:04d}' for m in range(1,9)])
        self.assertNotEqual(current.get('requiredMethod'), 'HISTORY_SHARE')
        self.assertEqual(task_allocation_window(question, None, current, prior)['periods'], current['periods'])
        self.assertIsNone(requested_allocation_history('查2025年前8个月实绩。'))
        self.assertIsNone(requested_allocation_history(question.replace('2025年前8个月实绩', '2025年前8个月预算')))
        self.assertIsNone(requested_allocation_history(question.replace('2025年前8个月实绩',
                                                                        '2024年全年实际和2025年前8个月实绩')))

    months = [f'2025Y{m:04}' for m in range(1, 13)]
    window = {'quote': '2025年全年', 'periods': months, 'requiredMethod': 'HISTORY_SHARE'}

    def test_original_form_member_caption_and_native_code_identify_the_same_unit(self):
        from analysis_extension.allocation_material import history_request
        unit = {'dimensions':{'MD_ORG':'E12'},'dimensionNames':{'MD_ORG':'E12 明细单位'},
                'taskName':'年度','formName':'费用','context':{'sourceId':'source','snapshotId':'snapshot'}}
        other_unit = {**unit,'dimensions':{'MD_ORG':'E13'},'dimensionNames':{'MD_ORG':'明细单位'}}
        plain_caption = {**unit,'dimensionNames':{'MD_ORG':'明细单位'}}
        for population in ('明细单位','E12','E12 明细单位'):
            query = history_request([unit,plain_caption], ['分项甲','分项乙'], self.window, {'population':population})
            self.assertEqual(query[1]['intentDraft']['dimensionScopes'][0]['selector']['members'], ['明细单位'])
        for rows, population in (([unit], '另一单位'), ([unit], '明细'), ([unit, other_unit], '明细单位')):
            self.assertIsNone(history_request(rows, ['分项甲','分项乙'], self.window, {'population':population}))

    def test_monthly_structure_locates_a_fresh_annual_read_for_the_same_member_coordinates(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock, patch
        from analysis_extension.allocation_material import annual_component_request, component_quota_window, offer_annual_inputs
        periods = self.months[:2]
        window = {**self.window,'periods':periods,'quotaYear':'2027'}
        intent = {'population':'明细单位','metric':'服务类'}
        context = {'sourceId':'src','snapshotId':'ss'}
        names = {'root':'服务类','a':'机房','b':'维护'}
        def row(member, period, scene):
            r = self.fact(member, period, scene, 100)
            return {**r,'factId':member+period,'stepId':'s','cellKey':member+period,
                    'observationId':period,'captureRef':'c'+period,'context':context,
                    'formName':'费用','taskName':'年度','dimensionNames':{'cost':names[member],'MD_ORG':'明细单位'}}
        facts = [row(m,p,'ACTUAL') for p in periods for m in names]
        def trace(p):
            root = 'root'+p
            return {'formulaTrace':{'structureComplete':True,'targetFactRef':root,
                    'nodes':[{'factRef':root,'dependencies':[{'factRef':'a'+p},{'factRef':'b'+p}]}]}}
        artifact = {'facts':facts,'derivedValues':[trace(p) for p in periods]}
        each = {**window, 'componentQuotas': True}
        self.assertEqual(component_quota_window(artifact, each, intent)['requestedMembers'], ['机房','维护'])
        self.assertIs(component_quota_window(artifact, window, intent), window)
        self.assertIs(component_quota_window(artifact, each, {**intent,'population':'其他单位'}), each)
        names['c'] = '运维'
        annual_trace = trace('2027N0001')
        annual_trace['formulaTrace']['nodes'][0]['dependencies'][1]['factRef'] = 'c2027N0001'
        revised = {'facts':[*facts,*(row(m,'2027N0001','BUDGET') for m in ('root','a','c'))],
                   'derivedValues':[*artifact['derivedValues'],annual_trace]}
        self.assertEqual(component_quota_window(revised,each,intent)['requestedMembers'], ['机房','运维'])
        query = annual_component_request(artifact, window, intent)
        self.assertEqual(query['scope']['periodRequest']['start'], {'type':'YEAR','year':2027})
        self.assertEqual(query['groupBy'], [])
        self.assertEqual([t['businessPhrases'][0]['text'] for t in query['intentDraft']['targets']], ['机房','维护'])
        for changed in ({'population':'另一家'}, {'metric':'成本'}):
            self.assertIsNone(annual_component_request(artifact, window, {**intent, **changed}))
        self.assertIsNone(annual_component_request(artifact, self.window, intent))
        annual = [row(m,'2027N0001','BUDGET') for m in ('a','b')]
        state = {'queryIntent':intent, 'request':'按整元拆分'}
        service = SimpleNamespace(turn=SimpleNamespace(state=state), allocation_reader=AsyncMock(return_value={'captureRef':'annual'}),
                allocation_precision=[], owner='test', sources=Mock(), store=Mock())
        service.sources.catalog.return_value = annual
        with patch('analysis_extension.source_views.register_selections', side_effect=lambda t,s: [{'sourceRef':r['captureRef']} for r in s]):
            ready = asyncio.run(offer_annual_inputs(service,artifact,window))
            self.assertEqual((ready['annualCount'],ready['actualCount'],ready['monthlyPlan']['places']),(2,4,0))
            self.assertEqual(ready,asyncio.run(offer_annual_inputs(service,artifact,window)))
            service.allocation_reader.assert_awaited_once()
            state['allocationRevisionSources'].clear()
            service.sources.catalog.return_value = [dict(annual[0],value=None,valueState='NO_DATA'),annual[1]]
            with self.assertRaisesRegex(AnalysisError, '年度额度为空'):
                asyncio.run(offer_annual_inputs(service,artifact,window))
            service.sources.catalog.return_value = [dict(r,context={'sourceId':'src','snapshotId':'other'}) for r in annual]
            with self.assertRaises(AnalysisError):
                asyncio.run(offer_annual_inputs(service,artifact,window))
            state['executionPolicy'] = {'sourceQueries':False}
            count = service.allocation_reader.await_count
            self.assertIsNone(asyncio.run(offer_annual_inputs(service,artifact,window)))
            self.assertEqual(service.allocation_reader.await_count,count)

    def test_annual_components_and_history_have_separate_receipt_requirements(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from analysis_extension.allocation_material import component_history_plans, publication_plan_guidance
        service = SimpleNamespace(allocation_precision=[], turn=SimpleNamespace(state={'request':'按整元分月'}))
        window = {**self.window, 'quotaYear':'2027'}
        rows = [dict(r, factId=r['ref']) for r in self.facts({'电话费':[1]*12, '专线费':['NO_DATA']*12})]
        root = dict(self.fact('通讯类','2027N0001','BUDGET',2400), factId='parent')
        quotas = [r for r in rows if r['dimensions']['MD_SCENE']=='BUDGET']
        trace = {'targetFactRef':'parent','nodes':[{'factRef':'parent','dependencies':[{'factRef':q['factId']} for q in quotas]}]}
        artifact = {'facts':[root,*rows], 'derivedValues':[{'formulaTrace':trace}]}
        def choices(art, **override):
            return component_history_plans(service,art,{**window,**override},'fixed-input')
        ready, = choices(artifact)
        self.assertEqual(ready['historyStatus'],'READY')
        self.assertEqual(ready['calculation']['monthlyPlan']['members'],['电话费','专线费'])
        self.assertEqual(ready['calculation']['monthlyPlan']['places'],0)
        missing = {**artifact,'facts':artifact['facts'][:-1]}
        self.assertEqual(choices(missing)[0]['historyStatus'],'NEEDS_HISTORY')
        with patch('analysis_extension.prepared_inputs.freeze_input_set',return_value={'inputSetRef':'fixed-input'}):
            guidance = publication_plan_guidance(service,missing,window)
        self.assertEqual(guidance['requiredInput'],'MONTHLY_PLAN')
        self.assertNotIn('budgetQuery',guidance)
        self.assertFalse(choices({'facts':artifact['facts']}))
        self.assertFalse(choices(artifact,quotaYear='2028'))
        self.assertFalse(choices(artifact,requiredMethod='GUIDED'))
        self.assertFalse(choices(artifact,requestedMembers=['电话费','其他费用']))
        subset, = choices(artifact,requestedMembers=['电话费'])
        self.assertEqual(subset['calculation']['monthlyPlan']['members'],['电话费'])
        other = deepcopy(artifact)
        other['facts'][1]['dimensions']['MD_ORG'] = 'another-org'
        self.assertFalse(choices(other))
        self.assertFalse(choices(other,requestedMembers=['电话费','专线费']))

    def test_recovery_reuses_confirmed_empty_history_but_not_a_missing_receipt(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from analysis_extension.allocation_material import history_plan_recovery
        state = {'request':'按整元分月','queryIntent':{'metric':'线路费'}}
        service = SimpleNamespace(allocation_precision=[], turn=SimpleNamespace(state=state))
        artifact = {'facts':[{**r,'factId':r['ref']} for r in self.facts({'线路费':['NO_DATA']*12})]}
        window = {**self.window, 'quotaYear':'2027'}
        with patch('analysis_extension.prepared_inputs.freeze_input_set',return_value={'inputSetRef':'frozen'}) as freeze:
            recovery = history_plan_recovery(service,artifact,window)
            self.assertEqual(recovery['inputSetRef'],'frozen')
            self.assertEqual(recovery['monthlyPlan']['places'],0)
            self.assertEqual(recovery['monthlyPlan']['members'],['线路费'])
            self.assertIsNone(history_plan_recovery(service,artifact,{**window,'componentQuotas':True}))
            self.assertIsNone(history_plan_recovery(service,artifact,{**window,'quotaYear':'2028'}))
            self.assertIsNone(history_plan_recovery(service,{'facts':artifact['facts'][:-1]},window))
            self.assertEqual(freeze.call_count,1)

    def test_reading_each_annual_quota_is_distinct_from_estimating_parts_of_one_total(self):
        for instruction, separate in (
                ('先查各分项的年度额度', True),
                ('按每个科目的全年预算编制', True),
                ('把一笔年度总额度按各分项历史占比分配', False),
                ('用年度总额测算各分项的年度额度', False),
                ('无需查询各分项的年度额度', False)):
            text = '编制2027年的预算，' + instruction + '，参考2025年全年实际数分月。'
            with self.subTest(instruction=instruction):
                window = task_allocation_window(text,'2025年全年',None,None)
                self.assertEqual(bool(window.get('componentQuotas')),separate)

    def test_same_yuan_quota_from_an_older_cell_keeps_the_previous_plan(self):
        from analysis_extension.allocation_evidence import annual_scope, stored_quota_scopes
        from analysis_extension.models import digest
        fact = self.fact('费甲','2031N0001','BUDGET',400)
        fact['dimensions']['MD_CURRENCY']='CNY'
        old = {**fact,'unit':None,'scale':None}
        current = {**fact,'unit':'元','scale':'1'}
        legacy = digest([old['bindingRef'],old['measureCode'],old['dimensions'],None,None,
                         str(Decimal(old['value']).normalize())])
        expected = {'费甲':annual_scope(current)}
        proof = {'annualScopes':{'费甲':legacy}}
        self.assertEqual(annual_scope(old),annual_scope(current))
        self.assertEqual(stored_quota_scopes(proof,{'facts':[old]}),expected)
        self.assertEqual(stored_quota_scopes(proof,{}),proof['annualScopes'])
        for changed in ({'unit':'万元'}, {'scale':'100'}, {'value':'410'},
                        {'dimensions':{**fact['dimensions'],'MD_CURRENCY':'USD'}}):
            self.assertNotEqual(annual_scope({**current,**changed}),annual_scope(old))

    def test_monthly_batch_and_its_form_cell_count_once_but_conflicting_observations_require_selection(self):
        from analysis_extension.allocation_evidence import distinct_observations
        data = self.facts({'服务费':[1]*11+[11]})
        original = {**data[1], 'context':{'sourceId':'s','contextId':'c','snapshotId':'v'}}
        batch = {**original,'ref':'batch','batchId':'b','sourceMeasureCode':'JE','measureCode':'metric1'}
        cell = {**original,'ref':'cell','observationId':'o','cellKey':'12:6'}
        for pair in ((cell, batch), (batch, cell)):
            self.assertEqual(distinct_observations(pair),[batch])
            self.assertEqual(distinct_observations(pair, {'cell'}),[cell])
            _, outputs, proof = self.calculate([data[0], *pair, *data[2:]])
            self.assertEqual(Decimal(outputs[0]['rows'][-1]['values']['m1']),600)
            self.assertEqual(proof['historyPositions'],12)
        for other in ({**cell,'value':'2'}, {**cell,'context':{**cell['context'],'snapshotId':'different'}},
                      {**cell,'unit':'万元'}, {**cell,'value':None,'valueState':'NO_DATA'}):
            with self.subTest(other=other), self.assertRaisesRegex(AnalysisError,'多份历史来源'):
                self.calculate([data[0],batch,other,*data[2:]])

    def test_named_history_weights_and_fixed_schedule_use_one_target_budget_year(self):
        question = ('编制2027年的月度预算，电话费分别按自己2025年全年的实际支出拆。'
                    '专线费在6月和12月各确认一半，给我月度预算建议数。')
        window = task_allocation_window(question, '2025年全年', None, None)
        self.assertEqual(window['quotaYear'], '2027')
        self.assertIn('电话费', window['memberShareInstructions'][0])
        data = self.facts({'电话费': [1]*11+[13], '专线费': [1]*12})
        fixed = [{'member':'电话费', 'weights':[1]*12},
                 {'member':'专线费', 'weights':[0]*5+[1]+[0]*5+[1]}]
        _, outputs, proof = self.calculate(data, fixed, window=window)
        self.assertEqual(proof['verifiedShareMembers'], ['电话费'])
        self.assertEqual(proof['quotaYears'], ['2027'])
        self.assertTrue(verified_plan({'derivedValues': [{**outputs[0], 'allocationEvidence':proof}]}, window, ()))
        self.assertFalse(verified_plan({'derivedValues': [{**outputs[0], 'allocationEvidence':proof}]},
                                      {**window, 'quotaYear':'2028'}, ()))
        with self.assertRaisesRegex(AnalysisError, '编制年度'):
            self.calculate(data, fixed, window={**window,'quotaYear':'2028'})

    def test_fixed_payment_dates_do_not_require_history_for_that_member(self):
        actual = self.facts({'数据服务费': [1] * 11 + [13], '维护费': []})
        rule = {'member': '维护费', 'weights': [0] * 5 + [1] + [0] * 5 + [1]}
        for remaining in ('数据服务费分别按自己2025年全年的实际支出拆', '其余结合2025年全年的实际支出判断'):
            question = '编2027年预算。维护费在6月和12月各确认一半。' + remaining
            window = task_allocation_window(question, '2025年全年', None, None)
            with self.subTest(remaining=remaining):
                basis, output, proof = self.calculate(actual, [rule], window, method='HISTORY_SHARE')
                self.assertEqual((basis['method'], proof['method']), ('GUIDED', 'GUIDED'))
                self.assertEqual(proof['historyPositions'], 12)
                self.assertEqual([Decimal(r['values']['m2']) for r in output[0]['rows']],
                                 [Decimal(600) * i for i in rule['weights']])
                self.assertEqual(Decimal(output[0]['rows'][-1]['values']['m1']), 650)
                self.assertEqual(verify_allocation({**basis, 'method':'HISTORY_SHARE'}, window, actual, output), proof)
        for strict in (self.window, {**self.window, 'requiredMethods': ['HISTORY_SHARE','GUIDED']}):
            with self.subTest(strict=strict), self.assertRaisesRegex(AnalysisError, '缺少历史月份'):
                self.calculate(actual, [rule], strict, method='HISTORY_SHARE')

    def fact(self, member, period, scene, value, state='PRESENT'):
        return {'ref': member + period, 'bindingRef': '管理费', 'measureCode': 'JE', 'unit': '元',
                'dimensions': {'DATATIME': period, 'MD_SCENE': scene, 'MD_ORG': 'org', 'cost': member},
                'dimensionNames': {'cost': member}, 'valueState': state,
                'value': str(value) if value is not None else None}

    def facts(self, series):
        rows = []
        for member, values in series.items():
            rows.append(self.fact(member, '2027N0001', 'BUDGET', 1200))
            for month, value in zip(self.months, values):
                state = value if isinstance(value, str) else 'PRESENT'
                rows.append(self.fact(member, month, 'ACTUAL', value if state == 'PRESENT' else None, state))
        return rows

    def calculate(self, inputs, rules=(), window=None, method='GUIDED', missing_month_weight=None):
        window = window or self.window
        members = [r['dimensions']['cost'] for r in inputs if r['dimensions']['MD_SCENE'] == 'BUDGET']
        spec = {'annualPeriod': '2027N0001', 'annualScenario': 'BUDGET', 'members': members,
                'memberDimension': 'cost', 'historyScenario': 'ACTUAL', 'method': method,
                'places': 0, 'rules': list(rules)}
        if missing_month_weight:
            spec['missingMonthWeight'] = missing_month_weight
        basis, code = compile_plan(spec, window, inputs)
        by_ref = {r['ref']: r for r in inputs}
        outputs = products(evaluate(code, inputs, None), by_ref, list(by_ref), 'org', 'run')
        return basis, outputs, verify_allocation(basis, window, inputs, outputs)

    def test_history_allocations_and_following_formula_have_independent_precision(self):
        for values, policy in (([100] * 11 + [101], None), ([100, 100, 101], 'OBSERVED_MEAN')):
            with self.subTest(months=len(values)), localcontext() as caller:
                caller.clear_flags()
                rows = self.facts({'电话费': values})
                window = {**self.window, 'periods': self.months[:len(values)]}
                _, outputs, _ = self.calculate(rows, window=window, method='HISTORY_SHARE', missing_month_weight=policy)
                amounts = [Decimal(r['values']['m1']) for r in outputs[0]['rows']]
                self.assertEqual(len(amounts), 12)
                self.assertEqual(sum(amounts), Decimal(rows[0]['value']))
                self.assertEqual(Expression('10+20').evaluate({}.__getitem__), 30)
                self.assertFalse(caller.flags[Inexact])

    def test_published_history_uses_original_amounts_and_survives_recompilation(self):
        from types import SimpleNamespace
        from analysis_extension.allocation_history_display import historical_actuals, missing_history_tables
        from analysis_extension.report_markdown import parser

        records = self.facts({'电话费': [0, 30] + [15] * 10, '专线费': ['NO_DATA'] * 12})
        basis, outputs, proof = self.calculate(records, method='HISTORY_SHARE')
        plan = outputs[0]
        plan['allocationEvidence'] = proof
        run = {'runRef': plan['pythonRunRef'], 'allocation': basis, 'inputRecords': records}
        artifact = {'facts': [], 'scope': {}, 'derivedValues': outputs, 'pythonRuns': [run], 'plan': {'workPlan': []}}
        artifact['pythonRuns'][0]['inputRecords'] = records + [dict(records[1], ref='other', value='999',
            dimensions={**records[1]['dimensions'], 'MD_ORG': 'elsewhere'})]
        service = SimpleNamespace(turn=SimpleNamespace(state={'allocationHistory': self.window}))
        trend = next(iter(trend_catalog(artifact)))
        draft = {'title': '预算建议', 'datasets': [{'key': 'plan', 'valueRef': plan['derivedId']}],
                 'markdown': f'## 2025 年实际支出\n\n对照历史明细。\n\n## 2027 年预算建议\n\n![分月建议](charts/{trend}.svg)'}
        doc = compile_document(artifact, draft, service=service)
        history = '### 2025 年逐月实际数'
        self.assertLess(doc['markdown'].index(history), doc['markdown'].index('## 2027 年预算建议'))
        self.assertIn('| 2025年1月 | 0 | 无数据 |', doc['markdown'])
        self.assertIn('| 2025年2月 | 30 | 无数据 |', doc['markdown'])
        self.assertIn('| 期间合计 | 180 | — |', doc['markdown'])
        self.assertNotIn('999', doc['markdown'])
        self.assertEqual(Decimal(plan['rows'][1]['values']['m1']), 200)
        grids = historical_actuals(artifact)
        self.assertFalse(missing_history_tables(grids, doc['html']))
        self.assertTrue(missing_history_tables(grids, '<details><summary>来源</summary>' +
                                              parser().render(doc['markdown']) + '</details>'))
        again = compile_document(artifact, {**draft, 'markdown': doc['markdown']}, service=service)
        self.assertEqual(again['markdown'].count(history), 1)
        self.assertNotIn(history, compile_document(artifact, draft)['markdown'])
        html = f'<html><head></head><body><main><div data-analysis-trend="{trend}"></div></main></body></html>'
        authored = compile_document(artifact, {'title': '预算建议', 'html': html, 'datasets': draft['datasets']},
                                    service=service)
        self.assertLess(authored['html'].index('<h3>2025 年逐月实际数'), authored['html'].index(f'<div data-analysis-trend="{trend}"'))

    def test_current_guided_report_displays_only_the_history_of_its_compared_plan(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from analysis_extension.allocation_history_display import report_historical_actuals
        records = self.facts({'电话费':[0,30]+[15]*10})
        basis, outputs, proof = self.calculate(records,method='HISTORY_SHARE')
        old = dict(outputs[0], allocationEvidence=proof)
        prior = {'analysisRef':'old','publicationState':'PUBLISHED','derivedValues':[old],
                 'pythonRuns':[{'runRef':old['pythonRunRef'],'allocation':basis,'inputRecords':records}]}
        current = {'derivedId':'guided','allocationEvidence':{'method':'GUIDED','annualScopes':proof['annualScopes']}}
        artifact = {'derivedValues':[current]}
        ref = {'analysisRef':'old','outputRef':old['derivedId']}
        store = Mock()
        store.get_analysis.return_value = prior
        service = SimpleNamespace(store=store,owner='a')
        self.assertFalse(report_historical_actuals(service,artifact,{}))
        store.get_analysis.assert_not_called()
        grid, = report_historical_actuals(service,artifact,{'guided':ref})
        self.assertEqual(grid['planRef'],'guided')
        self.assertEqual(sum(grid['columns'][0][2]),180)
        store.get_analysis.assert_called_once_with('a','old')
        self.assertFalse(report_historical_actuals(service,artifact,{'guided':{**ref,'outputRef':'another'}}))
        other_scope = {'derivedValues':[{'derivedId':'guided','allocationEvidence':{'annualScopes':{'电话费':'other unit'}}}]}
        self.assertFalse(report_historical_actuals(service,other_scope,{'guided':ref}))

    def test_history_table_stops_at_the_last_observed_month(self):
        from analysis_extension.allocation_history_display import historical_actuals
        records = self.facts({'话费': [1, 2, 3]})
        window = {**self.window, 'periods': self.months[:3], 'quote': '2025年前3个月'}
        basis, outputs, proof = self.calculate(records, window=window, method='HISTORY_SHARE',
                                               missing_month_weight='OBSERVED_MEAN')
        outputs[0]['allocationEvidence'] = proof
        artifact = {'derivedValues': outputs,
                    'pythonRuns': [{'runRef': outputs[0]['pythonRunRef'], 'allocation': basis, 'inputRecords': records}]}
        for archived in (False, True):
            if archived:
                proof.pop('historyPeriods')
            grid, = historical_actuals(artifact)
            self.assertEqual(grid['periods'], window['periods'])
            self.assertEqual(grid['columns'][0][2], [1, 2, 3])
            self.assertEqual(len(outputs[0]['rows']), 12)

    def test_user_method_survives_guided_rule_and_old_publication(self):
        rows = self.facts({'电话费': [1]*11 + [11]})
        basis, outputs, proof = self.calculate(rows)
        self.assertEqual(Decimal(outputs[0]['rows'][-1]['values']['m1']), 600)
        equal = [{'member': '电话费', 'weights': [1]*12}]
        with self.assertRaisesRegex(AnalysisError, '实际占比不符'):
            self.calculate(rows, equal)
        old = {'quote': self.window['quote'], 'periods': self.months}
        _, _, guided = self.calculate(rows, equal, window=old)
        artifact = {'derivedValues': [{'allocationEvidence': guided}]}
        self.assertTrue(verified_plan(artifact, old, ()))
        self.assertFalse(verified_plan(artifact, self.window, ()))
        self.assertTrue(verified_plan({'derivedValues': [{'allocationEvidence': proof}]}, self.window, ()))
        retry = history_retry_plan({**basis, 'rules': equal}, self.window, rows)
        self.assertEqual(retry['method'], 'HISTORY_SHARE')
        self.assertNotIn('rules', retry)

    def test_mixed_members_have_independent_weights_and_visible_conclusions(self):
        from analysis_extension.allocation_history_display import historical_actuals
        rows = self.facts({'电话费': [1]*11 + [11], '宽带费': [0]*12, '专线费': ['NO_DATA']*12,
                           '车载费': [0]*6 + ['NO_VALUE']*6})
        rules = [{'member': '宽带费', 'weights': [0]*11 + [1]}]
        basis, outputs, proof = self.calculate(rows, rules)
        self.assertEqual(proof['historyBasis'], {'电话费': 'ACTUAL_SHARES', '宽带费': 'ALL_ZERO',
                                                '专线费': 'NO_DATA', '车载费': 'ZERO_OR_EMPTY'})
        self.assertEqual(proof['historyPositions'], 48)
        for i, expected in enumerate((600, 1200, 100, 100), 1):
            column = 'm' + str(i)
            self.assertEqual(Decimal(outputs[0]['rows'][-1]['values'][column]), expected)
            self.assertEqual(sum(Decimal(row['values'][column]) for row in outputs[0]['rows']), 1200)
        outputs[0]['allocationEvidence'] = proof
        run = {'runRef': outputs[0]['pythonRunRef'], 'allocation': basis, 'inputRecords': rows}
        artifact = {'facts': [], 'scope': {}, 'derivedValues': outputs, 'pythonRuns': [run], 'plan': {'workPlan': []}}
        grid, = historical_actuals(artifact)
        history = {name: values for name, _, values in grid['columns']}
        self.assertEqual(history['宽带费'], [0] * 12)
        self.assertEqual(history['专线费'], [None] * 12)
        self.assertTrue(verified_plan(artifact, self.window, ()))
        ref = outputs[0]['derivedId']
        trend = next(iter(trend_catalog(artifact)))
        docs = [{'markdown': f'## 编制结果\n\n![月度建议](charts/{trend}.svg)\n\n## 结论\n\n请业务部门复核。'},
                {'html': f'<html><head></head><body><main><div data-analysis-trend="{trend}"></div>'
                         '<section class="summary">编制结论</section></main><footer>落款</footer></body></html>'}]
        for source in docs:
            doc = compile_document(artifact, {'title': '费用分月', **source, 'datasets': [{'key': 'plan', 'valueRef': ref}]})
            for key in (('html', 'markdown') if 'markdown' in source else ('html',)):
                self.assertIn('宽带费在2025年全年各月实际发生额均为零', doc[key])
                self.assertIn('专线费在2025年全年所查各月均未返回实际金额', doc[key])
                self.assertIn('其余月份未返回实际金额', doc[key])
                self.assertIn('AI 建议数', doc[key])
                self.assertNotIn('电话费在2025年全年各月实际发生额均为零', doc[key])
            if 'html' in source:
                self.assertLess(doc['html'].index('AI 建议数'), doc['html'].index('<footer>'))

    def test_unqueried_wrong_scope_and_unavailable_months_cannot_be_estimates(self):
        for mutation in ('absent', 'wrong_org', 'forecast', 'failed', 'duplicate'):
            with self.subTest(mutation=mutation):
                rows = self.facts({'网费': [0]*12})
                if mutation == 'absent':
                    rows.pop()
                elif mutation == 'wrong_org':
                    rows[-1]['dimensions']['MD_ORG'] = 'other'
                elif mutation == 'forecast':
                    rows[-1]['dimensions']['MD_SCENE'] = 'FORECAST'
                elif mutation == 'failed':
                    rows[-1].update(value=None, valueState='NOT_LOADED')
                else:
                    rows.append({**deepcopy(rows[-1]), 'ref': 'second'})
                with self.assertRaises(AnalysisError):
                    self.calculate(rows, [{'member': '网费', 'weights': [1]*12}])
        self.assertTrue(usable_input({'factId': 'f', 'value': None, 'valueState': 'NO_DATA'}))
        self.assertFalse(usable_input({'derivedId': 'd', 'value': None, 'valueState': 'NO_DATA'}))

    def test_zero_row_range_must_identify_the_member_periods_and_actual_scenario(self):
        ctx = {'target': {'formBindingKey': '管理费'}, 'baseContext': {'snapshotId': 's'}, 'period': '2025N0001'}
        item = {'context': ctx, 'rows': [], 'resultSetId': 'set'}
        metric = {'context': ctx, 'measureCode': 'JE', 'name': 'metric1',
                  'selectedDimensions': {'MD_ORG': 'org', 'MD_SCENE': 'ACTUAL', 'cost': '网费'}}
        native = {'rows': [], 'rowCount': 0, 'resolvedPeriods': [{'dimCode': 'DATATIME', 'values': self.months}]}
        batch = {'disposition': 'SUCCEEDED', 'batchId': 'b', 'data': native, 'metrics': [metric],
                 'request': {'batchDimensions': [{'dimCode': 'DATATIME'}]}}
        data = {'stepResults': [{'batchResults': [batch]}]}
        reads = monthly_empty_reads('capture', data, item)
        rows = self.facts({'网费': []})
        _, _, proof = self.calculate(rows, window={**self.window, 'emptyHistoryReads': reads})
        self.assertEqual(proof['historyBasis'], {'网费': 'NO_DATA'})
        self.assertEqual(set(proof['emptyHistorySources']['网费'].values()), {'capture/set/b'})
        for changes in ({'scene': 'FORECAST'}, {'bindingRef': '销售费'}, {'periods': self.months[1:]}):
            with self.assertRaises(AnalysisError) as caught:
                self.calculate(rows, window={**self.window, 'emptyHistoryReads': [{**reads[0], **changes}]})
            self.assertTrue(caught.exception.details['requiresSourceQuery'])
        for change in ({'disposition': 'FAILED'}, {'request': {'resultWhere': 'amount>0'}},
                       {'request': {'batchDimensions': [{'dimCode': 'MD_ORG'}]}}):
            self.assertEqual(monthly_empty_reads('capture', {'stepResults': [{'batchResults': [{**batch, **change}]}]}, item), [])
        self.assertEqual(monthly_empty_reads('capture', {**data, 'valueFilter': {'status': 'EXECUTED'}}, item), [])

    def test_declaration_binds_the_current_instruction(self):
        question = '用费用表2025年全年逐月实际占比，把2027年年度预算额度分到12个月。'
        expected = {**self.window, 'quotaYear': '2027'}
        self.assertEqual(task_allocation_window(question, None, None, None), expected)
        self.assertEqual(task_allocation_window(question, '2025年全年逐月实际', None, None, question[:-1]), expected)
        guided = '参考2025年全年实际支出，结合业务安排把年度预算分到12个月，和上一版按历史占比的方案比较。'
        self.assertNotIn('requiredMethod', task_allocation_window(guided, None, None, None))
        with self.assertRaises(AnalysisError):
            task_allocation_window(guided, None, None, None, '历史占比')

    def test_spending_profile_can_set_monthly_weights_or_inform_a_business_plan(self):
        quote = '按各项费用在2025年全年的实际支出节奏'
        question = f'编2027年月度预算，先查各分项年度额度，再{quote}，给我一版1—12月的建议数。'
        self.assertEqual(task_allocation_window(question, None, None, None, quote),
                         {**self.window, 'quotaYear': '2027', 'componentQuotas': True})
        guided = question.replace('再' + quote, '参考2025年全年的实际支出节奏，按今年合同约定的月份付款')
        self.assertNotIn('requiredMethod', task_allocation_window(guided, None, None, None))
        with self.assertRaises(AnalysisError):
            task_allocation_window(guided, None, None, None, '实际支出节奏')

    def test_business_schedule_can_quote_historical_reference_without_requesting_historical_weights(self):
        reference = '其余项目根据实际支出来判断'
        question = f'请编制2027年月度预算，参考2026年前11个月的实际支出。专线费在6月和12月各确认一半，{reference}。'
        period = '2026年前11个月'
        expected = task_allocation_window(question, period, None, None)
        self.assertNotIn('requiredMethod', expected)
        self.assertEqual(task_allocation_window(question, period, None, None, reference), expected)
        with self.assertRaises(AnalysisError):
            task_allocation_window(question, period, None, None, '该部分按历史占比分月')

    def test_guided_plan_with_confirmed_zero_history_can_still_offer_a_reconciled_amount(self):
        rows = self.facts({'租线费': [0]*12})
        window = {'quote': self.window['quote'], 'periods': self.months}
        _, outputs, proof = self.calculate(rows, window=window)
        self.assertEqual(proof['historyBasis'], {'租线费': 'ALL_ZERO'})
        self.assertEqual([Decimal(row['values']['m1']) for row in outputs[0]['rows']], [100]*12)

    def test_current_history_source_can_precede_the_allocation_instruction(self):
        q = '把2027年年度额度分到12个月。取2025年全年实际支出，按各月占比分配。'
        for quote in (None, '取2025年全年实际支出，按各月占比分配'):
            window = task_allocation_window(q, None, None, None, quote)
            self.assertEqual(window, {**self.window, 'quotaYear': '2027'})
            rows = self.facts({'电话费': [1]*11+[11]})
            with self.assertRaisesRegex(AnalysisError, '实际占比不符'):
                self.calculate(rows, [{'member': '电话费', 'weights': [1]*12}], window=window)
        for other in ('按各月合同金额占比分配', '不用按各月占比分配', '与上一版按各月占比的方案比较'):
            window = task_allocation_window(q.replace('按各月占比分配', other), None, None, None)
            self.assertNotIn('requiredMethod', window)

    def test_two_current_versions_require_two_proofs_for_the_same_quota(self):
        q = '把2027年年度额度分到12个月，给两版。第一版取2025年全年实际支出，按各月占比分配。第二版按月等额分摊。'
        window = task_allocation_window(q, None, None, None)
        self.assertEqual(window['requiredMethods'], ['HISTORY_SHARE', 'GUIDED'])
        self.assertTrue(window['guidedEqual'])
        rows = self.facts({'电话费': [1]*11+[11]})
        _, historical, share = self.calculate(rows, window=window, method='HISTORY_SHARE')
        guided_basis, business, guided = self.calculate(rows, window=window, method='GUIDED')
        self.assertEqual(Decimal(historical[0]['rows'][-1]['values']['m1']), 600)
        self.assertEqual(Decimal(business[0]['rows'][-1]['values']['m1']), 100)
        with self.assertRaisesRegex(AnalysisError, '等额方式'):
            verify_allocation(guided_basis, window, rows, historical)
        def passes(*proofs):
            return verified_plan({'derivedValues': [{'allocationEvidence': p} for p in proofs]}, window, ())
        self.assertTrue(passes(share, guided))
        for incomplete in ((share,), (guided,), (share, share), (share, {**guided, 'annualScopes': {'别的费用': 'other'}})):
            self.assertFalse(passes(*incomplete))
        rows = self.facts({'电话费': [0]*12})
        _, _, empty = self.calculate(rows, window=window, method='HISTORY_SHARE')
        self.assertEqual(empty['historyBasis'], {'电话费': 'ALL_ZERO'})
        self.assertFalse(passes(empty, empty))
        self.assertTrue(passes(empty, guided))

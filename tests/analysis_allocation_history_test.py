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
    def test_parts_of_a_single_metric_name_are_not_evidence_for_separate_quota_rows(self):
        name = '语音及数据服务费'
        question = '将语音及数据服务费的2027年年度额度用2025年全年实际占比分月。'
        plan = {'id':'p','method':'HISTORY_SHARE','userQuote':'用2025年全年实际占比分月'}
        intent = {'scope':'FORM_COMPONENTS','members':['语音','数据服务费'],'plans':[plan],'componentQuotas':True}
        def declare(text, args):
            return task_allocation_window(text, '2025年全年', None, None, intent=args, metric=name)
        with self.assertRaises(AnalysisError) as error:
            declare(question, intent)
        self.assertEqual(error.exception.details['unconfirmedMembers'], ['语音','数据服务费'])
        with self.assertRaisesRegex(AnalysisError, 'componentQuote') as parent_only:
            declare(question, {**intent,'members':[name]})
        self.assertFalse(parent_only.exception.details['requiresSourceQuery'])
        self.assertEqual(declare(question, {**intent,'members':[name],'componentQuotas':False})['requestedMembers'], [name])
        named = question + '只编语音和数据服务费两项。'
        self.assertEqual(declare(named, intent)['requestedMembers'], intent['members'])
        with_root = {**intent, 'members':[name, *intent['members']]}
        self.assertEqual(declare(named, with_root)['requestedMembers'], intent['members'])
        expand = '按表内两项明细分别编制。'
        self.assertEqual(declare(question + expand, {**intent, 'componentQuote':expand})['componentRoot'], name)

    def test_selected_published_quota_members_and_payment_exceptions_are_independent(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from analysis_extension.allocation_evidence import history_plan_choices, history_plan_reference, historical_baseline
        rows = self.facts({'通信费':[5]*12, '线路费':[3]*12, '租赁费':[2]*12})
        basis, tables, proof = self.calculate(rows, window={k:v for k,v in self.window.items() if k != 'requiredMethod'})
        self.assertEqual(proof['method'], 'GUIDED')
        table = {**tables[0], 'allocationEvidence':proof}
        artifact = {'analysisRef':'prior:2','publicationState':'PUBLISHED','derivedValues':[table],
                    'pythonRuns':[{'runRef':table['pythonRunRef'], 'inputRecords':rows, 'allocation':basis}]}
        state = {'businessContexts':[{'contextRef':'prior','analysisRef':'prior:2','status':'READY'},
                                     {'contextRef':'recent','analysisRef':'recent:1','status':'READY'}]}
        service = SimpleNamespace(owner='owner', turn=SimpleNamespace(state=state), store=Mock())
        service.store.get_analysis.side_effect = lambda _, ref: artifact if ref == 'prior:2' else {'publicationState':'DRAFT'}
        question = '沿用同一套年度额度。线路费在六月支付，其余看2025年全年实际。'
        opts = {'plans':[{'id':'new','method':'GUIDED','userQuote':'线路费在六月支付'}],
                'componentQuotas':True,'scope':'SELECTED_MEMBERS'}
        def declare(selected, **changes):
            return task_allocation_window(question, '2025年全年', None, None, intent={**opts, **changes},
                                          prior_members=selected)
        candidates = history_plan_choices(service, question, selected_scope=True, selected_contexts=['prior'])
        self.assertEqual(len(candidates), 1)
        plan = history_plan_reference(*candidates[0], artifact)
        self.assertEqual(set(plan['guidedPlan']['members']), set(proof['annualScopes']))
        roster = plan['members'].values()
        self.assertCountEqual(declare(roster)['requestedMembers'], ['通信费','线路费','租赁费'])
        self.assertEqual(declare(roster, members=['线路费'])['requestedMembers'], ['线路费'])
        with self.assertRaisesRegex(AnalysisError, 'componentQuote'):
            declare(())
        self.assertEqual(history_plan_choices(service, question, selected_scope=True, selected_contexts=['recent']), [])
        state.update(selectedContextRefs=['prior'], allocationBaselines=[plan['baseline']])
        self.assertEqual(historical_baseline(service, proof['annualScopes'], question), plan['baseline'])

    def test_reference_to_delivered_history_based_amounts_preserves_the_original_method(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from analysis_extension.allocation_evidence import history_plan_choices, complete_history_proof

        rows = self.facts({'线路费':[5]*12, '租赁费':[2]*12})
        basis, tables, proof = self.calculate(rows, window={k:v for k,v in self.window.items() if k != 'requiredMethod'})
        self.assertEqual(proof['method'], 'GUIDED')
        self.assertFalse(complete_history_proof(proof, required=True))
        table = {**tables[0], 'allocationEvidence':proof}
        document = {'analysisRef':'prior:2', 'publicationState':'PUBLISHED', 'derivedValues':[table],
                    'freeDocument': {'allocationOutputRefs': [table['derivedId']]},
                    'pythonRuns':[{'runRef':table['pythonRunRef'], 'inputRecords':rows, 'allocation':basis}]}
        prior = {'contextRef':'prior','analysisRef':'prior:2','status':'READY'}
        state = {'businessContexts':[prior]}
        service = SimpleNamespace(owner='user',turn=SimpleNamespace(state=state),store=Mock())
        service.store.get_analysis.return_value = document
        question = '沿用同一年度额度，按月拆分，说明和上一版的差别。'
        choices = history_plan_choices(service, question)
        self.assertEqual([(ref, t['derivedId']) for ref,t in choices], [('prior:2',table['derivedId'])])
        self.assertFalse(complete_history_proof(choices[0][1]['allocationEvidence'], required=True))
        for changes in ({'historyPositions': 0}, {'fixedRuleMembers': 1}, {'monthlyPositions': 0}):
            with self.subTest(changes=changes), patch.dict(proof, changes):
                self.assertEqual(history_plan_choices(service, question), [])
        with patch.dict(document['freeDocument'], allocationOutputRefs=[]):
            self.assertEqual(history_plan_choices(service, question), [])
        state['businessContexts'].append({'contextRef':'newer','status':'DIRECT'})
        self.assertEqual(history_plan_choices(service, question), [])
        self.assertTrue(history_plan_choices(service, question, selected_contexts=['prior']))

    def test_form_component_root_is_not_accepted_as_its_own_only_component(self):
        question = '查询线路费各分项的年度额度，按2025年全年实际节奏编2027年的月表。'
        intent = {'plans':[{'id':'plan','method':'GUIDED','userQuote':'按2025年全年实际节奏'}],
                  'componentQuote':'线路费各分项的年度额度','scope':'FORM_COMPONENTS','members':['线路费']}
        window = task_allocation_window(question, '2025年全年', None, None, intent=intent, metric='线路费')
        self.assertTrue(window['componentQuotas'])
        self.assertEqual(window['componentRoot'], '线路费')
        self.assertFalse(window.get('requestedMembers'))
        rows = self.facts({'线路费':[10]*12})
        with self.assertRaisesRegex(AnalysisError, '直接分项'):
            self.calculate(rows, window=window)
        single_intent = {'plans':intent['plans'], 'scope':'SELECTED_MEMBERS','componentQuotas':False,'members':['线路费']}
        single = task_allocation_window(question, '2025年全年', None, None, intent=single_intent, metric='线路费')
        _, tables, proof = self.calculate(rows, window=single)
        report = {'derivedValues':[{**tables[0],'allocationEvidence':proof}]}
        self.assertTrue(verified_plan(report, single))
        self.assertFalse(verified_plan(report, window))

    def test_quota_and_actual_scenario_names_resolve_to_the_same_native_codes(self):
        from analysis_extension.monthly_plan import bind_plan_coordinates
        from analysis_extension.allocation_evidence import matches_scenario, resolve_allocation_scenario
        question = '用2025年全年实际占比分月，2027年年度预算按整元列示。'
        intent = {'plans':[{'id':'split','method':'HISTORY_SHARE','userQuote':'用2025年全年实际占比分月'}],
                  'quotaYear':'2027','annualScenario':'预算'}
        window = task_allocation_window(question,'2025年全年',None,None,intent=intent)
        self.assertEqual(window['annualScenario'],'BUDGET')
        rows = self.facts({'线路费':['NO_DATA']*12})
        for caption in ('预算','预算数','BUDGET'):
            spec = {'annualPeriod':'2027N0001','annualScenario':caption,'historyScenario':'实际值',
                    'memberDimension':'cost','members':['线路费'],'method':'HISTORY_SHARE'}
            bound = bind_plan_coordinates(spec, rows, {})
            self.assertEqual((bound['annualScenario'],bound['historyScenario']), ('BUDGET','ACTUAL'))
            _, _, proof = self.calculate(rows, window={**window,'annualScenario':caption}, method='HISTORY_SHARE')
            self.assertEqual(proof['historyBasis']['线路费'], 'NO_DATA')
        with self.assertRaisesRegex(AnalysisError,'额度情景'):
            self.calculate(rows, window={**window,'annualScenario':'预计数'}, method='HISTORY_SHARE')
        self.assertFalse(matches_scenario({'dimensions':{'MD_SCENE':'ACTUAL'},
                                         'dimensionNames':{'MD_SCENE':'预算数'}}, '预算'))
        custom = [{'dimensions':{'MD_SCENE':c}, 'dimensionNames':{'MD_SCENE':'特定口径'}} for c in ('S1','S2')]
        with self.assertRaises(AnalysisError):
            resolve_allocation_scenario('特定口径', custom)
        self.assertEqual(resolve_allocation_scenario('S2',custom), 'S2')

    def test_only_declared_members_can_be_issued_even_when_more_facts_are_available(self):
        question = '按2025年全年实际拆分2027年预算，只编电话费和宽带费。'
        selected = ['电话费', '宽带费']
        window = task_allocation_window(question, '2025年全年', None, None, intent={
            'members': selected, 'plans':[{'id':'split','method':'HISTORY_SHARE','userQuote':'按2025年全年实际拆分'}]})
        all_rows = self.facts({name:[1]*12 for name in [*selected,'房租']})
        for chosen in (['电话费'], [*selected, '房租']):
            with self.subTest(chosen=chosen), self.assertRaises(AnalysisError):
                self.calculate([r for r in all_rows if r['dimensions']['cost'] in chosen], window=window, method='HISTORY_SHARE')
        spec = {'method':'HISTORY_SHARE', 'members':selected, 'annualScenario':'BUDGET','annualPeriod':'2027N0001',
                'memberDimension':'cost','historyScenario':'ACTUAL','places':0}
        basis, code = compile_plan(spec, window, all_rows)
        facts = {r['ref']:r for r in all_rows}
        output = products(evaluate(code, all_rows, None), facts, list(facts), 'org', 'run')
        proof = verify_allocation(basis, window, all_rows, output)
        self.assertEqual(set(proof['annualScopes']), set(selected))
        self.assertEqual(sum(Decimal(row['values'][c]) for row in output[0]['rows']
                             for c in ('m1','m2')), 2400)
        self.assertTrue(verified_plan({'derivedValues':[{'allocationEvidence':proof}]}, window))
        _, broad, old = self.calculate(all_rows, window=self.window, method='HISTORY_SHARE')
        self.assertFalse(verified_plan({'derivedValues':[{**broad[0],'allocationEvidence':old}]}, window))

    def test_frozen_guided_plan_must_cover_current_member_history_instructions(self):
        question = '编2027年电话费和房租月度预算。电话费按2025年全年实际占比，房租按月均摊。'
        intent = {'plans':[{'id':'mixed','method':'GUIDED','userQuote':'电话费和房租月度预算'}],
                  'members':['电话费','房租']}
        window = task_allocation_window(question, '2025年全年', None, None, intent=intent)
        strict = task_allocation_window(question, '2025年全年', None, None, intent={**intent,'shareMembers':['电话费']})
        rows = self.facts({'电话费':[0]*11+[100], '房租':[2]*12})
        rules = [{'member':member,'weights':[1]*12} for member in intent['members']]
        def run(window, rows):
            _, out, proof = self.calculate(rows, rules, window)
            return {'derivedValues':[{**out[0], 'allocationEvidence':proof}]}, [Decimal(r['values']['m1']) for r in out[0]['rows']]
        earlier, equal = run(window, rows)
        self.assertEqual(equal, [100]*12)
        self.assertTrue(verified_plan(earlier, window))
        self.assertFalse(verified_plan(earlier, strict))
        current, actual = run(strict, rows)
        self.assertTrue(verified_plan(current, strict))
        self.assertEqual(actual, [0]*11+[1200])
        for months in ([0]*12, ['NO_DATA']*12):
            fallback, monthly = run(strict, self.facts({'电话费':months, '房租':[2]*12}))
            self.assertTrue(verified_plan(fallback, strict))
            self.assertEqual(sum(monthly),1200)

    def test_changed_quotas_bind_comparison_and_publication_to_same_business_coordinates(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from analysis_extension.allocation_evidence import compare_allocation, historical_baseline
        question = '按2025年全年实际占比给出2027年调额前和调额后两版。'
        plans = [{'id':name, 'method':'HISTORY_SHARE','userQuote':quote} for name,quote in
                 [('old','调额前'),('new','调额后')]]
        window = task_allocation_window(question, '2025年全年', None, None,
                                        intent={'plans':plans,'compareQuotaChanges':True})
        def make(annual, plan_id, org='org'):
            rows = self.facts({'电话费':[1]*12})
            rows[0]['value'] = str(annual)
            for r in rows:
                r['dimensions']['MD_ORG'] = org
            _, tables, proof = self.calculate(rows, window=window, method='HISTORY_SHARE', plan_id=plan_id)
            return {**tables[0], 'allocationEvidence':proof}
        old, new = make(1200,'old'), make(1440,'new')
        artifact = {'derivedValues':[old,new]}
        self.assertTrue(verified_plan(artifact, window))
        self.assertFalse(verified_plan(artifact, {**window,'compareQuotaChanges':False}))
        self.assertFalse(verified_plan({'derivedValues':[old,make(1440,'new','other')]}, window))
        prior = {'analysisRef':'ana_old:1', 'publicationState':'PUBLISHED','derivedValues':[old]}
        delta = compare_allocation(new['allocationEvidence'],new,prior,old['derivedId'])
        self.assertEqual(Decimal(delta['annualDifferences']['电话费']),240)
        self.assertEqual({Decimal(row['difference']) for row in delta['largestChanges']}, {20})
        service = SimpleNamespace(owner='owner', store=Mock(),turn=SimpleNamespace(state={
            'businessContexts':[{'contextRef':'prior','analysisRef':prior['analysisRef'],'status':'READY'}]}))
        service.store.get_analysis.return_value = prior
        proof = new['allocationEvidence']
        result = historical_baseline(service, proof['annualScopes'], question, coordinates=proof['quotaCoordinates'])
        self.assertEqual(result, {'analysisRef':prior['analysisRef'],'outputRef':old['derivedId']})
        self.assertIsNone(historical_baseline(service, proof['annualScopes'], question))
        other = {**prior, 'analysisRef':'ana_alt:1', 'derivedValues':[make(1320,'old')]}
        service.turn.state['businessContexts'].append({'contextRef':'second','analysisRef':other['analysisRef'],'status':'READY'})
        service.store.get_analysis.side_effect=lambda _, ref: {prior['analysisRef']:prior, other['analysisRef']:other}[ref]
        with self.assertRaisesRegex(AnalysisError, '选择'):
            historical_baseline(service, proof['annualScopes'], question, coordinates=proof['quotaCoordinates'])
        service.turn.state['selectedContextRefs'] = ['prior']
        self.assertEqual(historical_baseline(service,proof['annualScopes'],question,coordinates=proof['quotaCoordinates']), result)

    def test_wording_and_equipment_units_do_not_set_allocation_method(self):
        from analysis_extension.allocation_evidence import allocation_method
        for verb in ('参考','参照'):
            for unit in ('条','台','份'):
                question = f'请编2027年月度预算建议数，{verb}2025年全年的实际支出。设备从1{unit}增到2{unit}。'
                window = task_allocation_window(question, '2025年全年', None, None)
                self.assertNotIn('requiredMethod', window)
                self.assertNotIn('fixedScheduleInstructions',window)
                with self.assertRaises(AnalysisError) as failure:
                    allocation_method(window,{})
                self.assertEqual(failure.exception.code,'ALLOCATION_INTENT')
                self.assertFalse(failure.exception.details['requiresSourceQuery'])
                for method in ('GUIDED','HISTORY_SHARE'):
                    self.assertEqual(allocation_method(window,{'method':method}),method)
                self.assertEqual(allocation_method(window,{'rules':[{'member':'设备费','weights':[1]*12}]}),'GUIDED')

    def test_one_plan_uses_both_years_and_discloses_an_empty_month(self):
        from analysis_extension.allocation_history_display import historical_actuals
        question = '按2025年、2026年的实际占比把2027年预算分到各月，只给一版。'
        declaration = {'plans': [{'id': 'share', 'method': 'HISTORY_SHARE', 'userQuote': '按2025年、2026年的实际占比'}]}
        window = task_allocation_window(question, ['2025年', '2026年'], None, None, intent=declaration)
        self.assertEqual(len(window['periods']), 24)
        with self.assertRaises(AnalysisError):
            task_allocation_window(question, '2026年', None, None, intent=declaration)
        rows = self.facts({'通信费': [20] + [10]*11})
        rows += [self.fact('通信费', f'2026Y{month:04}', 'ACTUAL', 10 if month < 12 else None,
                           'PRESENT' if month < 12 else 'NULL') for month in range(1, 13)]
        basis, outputs, proof = self.calculate(rows, window=window, method='HISTORY_SHARE', missing_month_weight='OBSERVED_MEAN')
        self.assertEqual(proof['historyPositions'], 24)
        self.assertEqual(proof['annualMembers'], 1)
        amounts = [Decimal(r['values']['m1']) for r in outputs[0]['rows']]
        self.assertEqual((amounts[0], amounts[-1], sum(amounts)), (144, 96, 1200))
        outputs[0]['allocationEvidence'] = proof
        artifact = {'derivedValues': outputs, 'pythonRuns': [{'runRef': outputs[0]['pythonRunRef'],
                    'allocation': basis, 'inputRecords': rows}]}
        self.assertTrue(verified_plan(artifact, window))
        grids = historical_actuals(artifact)
        self.assertEqual([g['periods'][0] for g in grids], ['2025Y0001', '2026Y0001'])
        self.assertIsNone(grids[1]['columns'][0][2][-1])
        with self.assertRaises(AnalysisError):
            self.calculate(rows[:-1], window=window, method='HISTORY_SHARE', missing_month_weight='OBSERVED_MEAN')

    def test_guided_plan_can_mix_contract_and_history_for_named_members(self):
        question = '参考2025年实际，2027年年度预算只做一版。三项分别为甲，乙和丙。其中甲按合同付款，乙按实际占比。'
        intent = {'plans': [{'id': 'mixed', 'method':'GUIDED', 'userQuote':'只做一版'}],
                  'members':['甲','乙','丙'], 'shareMembers':['乙']}
        window = task_allocation_window(question, '2025年', None, None, intent=intent)
        self.assertNotIn('requiredMethods', window)
        rules = [{'member':'甲', 'weights':[0]*11+[1]}]
        rows = self.facts({'甲':[1]*12, '乙':[0]*11+[100], '丙':[2]*12})
        _, _, proof = self.calculate(rows, rules, window=window)
        self.assertEqual(proof['verifiedShareMembers'], ['乙'])
        with self.assertRaises(AnalysisError):
            self.calculate([r for r in rows if r['dimensions']['cost'] != '丙'], rules, window=window)

    def test_source_version_and_quota_scenario_can_be_selected_explicitly(self):
        question = '用2027年预计额度，根据2025年实际占比分月。历史看上报版。'
        intent = {'plans':[{'id':'profile','method':'HISTORY_SHARE','userQuote':'根据2025年实际占比分月'}],
                  'annualScenario':'FORECAST', 'historyDimensions':{'MD_MGRVER':'REPORT'}, 'quotaYear':'2027'}
        window = task_allocation_window(question, '2025年', None, None, intent=intent)
        rows = self.facts({'通信费':[20]*12})
        rows[0]['dimensions'].update(MD_SCENE='FORECAST', MD_MGRVER='WORK')
        for row in rows[1:]:
            row['dimensions']['MD_MGRVER'] = 'REPORT'
        spec = {'method':'HISTORY_SHARE','annualPeriod':'2027N0001','annualScenario':'FORECAST',
                'memberDimension':'cost','members':['通信费'],'historyScenario':'ACTUAL'}
        basis, code = compile_plan(spec, window, rows)
        by_ref = {r['ref']:r for r in rows}
        outputs = products(evaluate(code, rows, None), by_ref, list(by_ref), 'org', 'run')
        proof = verify_allocation(basis, window, rows, outputs)
        self.assertEqual(proof['historyPositions'], 12)
        from analysis_extension.allocation_history_display import historical_actuals
        for row in rows[1:]:
            row.setdefault('dimensionNames', {})['MD_MGRVER'] = '上报版'
        outputs[0]['allocationEvidence'] = proof
        artifact = {'derivedValues': outputs, 'pythonRuns': [{'runRef': outputs[0]['pythonRunRef'],
                    'allocation': basis, 'inputRecords': rows}]}
        history, = historical_actuals(artifact)
        self.assertEqual(history['scope']['MD_MGRVER'], ('REPORT', '上报版'))
        with self.assertRaises(AnalysisError):
            verify_allocation(basis, {**window, 'annualScenario':'BUDGET'}, rows, outputs)
        with self.assertRaises(AnalysisError):
            verify_allocation(basis, {**window, 'historyDimensions':{}}, rows, outputs)

    def test_quoted_coordinates_do_not_change_the_allocation_grain(self):
        def window(question, quote, **options):
            declaration = {'scope': 'FORM_COMPONENTS', 'componentQuote': quote,
                           'plans': [{'id': 'p', 'method': 'HISTORY_SHARE', 'userQuote': '按各月占比'}], **options}
            return task_allocation_window(question, '2025年', None, None, intent=declaration,
                                          metric='线路及设备费', scope_labels=['运营费用', '乙单位'])

        for subject in ('《运营费用》线路及设备费', '乙单位／运营费用／线路及设备费', '线路及设备费'):
            with self.subTest(subject=subject):
                question = f'将{subject}的年度预算按2025年实际拆分，按各月占比列示。'
                requested = window(question, subject)
                self.assertFalse(requested.get('componentQuotas'))
                self.assertEqual(requested['requestedMembers'], ['线路及设备费'])
                with self.assertRaisesRegex(AnalysisError, 'componentQuote'):
                    window(question, subject, componentQuotas=True)
        instruction = '表内每种结算项目分别编一份月表'
        with self.assertRaises(AnalysisError) as unconfirmed:
            window(question + instruction, instruction)
        self.assertFalse(unconfirmed.exception.details['requiresSourceQuery'])
        self.assertEqual(unconfirmed.exception.details['field'], 'allocationIntent.componentQuotas')
        expanded = window(question + instruction, instruction, componentQuotas=True)
        self.assertEqual(expanded['componentRoot'], '线路及设备费')
        self.assertFalse(expanded.get('requestedMembers'))

    def test_one_quota_and_its_components_have_distinct_history_weights(self):
        question = '把线路费的2027年预算按2025年实际占比分月。'
        declaration = {'plans':[{'id':'plan', 'method':'HISTORY_SHARE', 'userQuote':'按2025年实际占比分月'}]}
        def declare(question, **options):
            return task_allocation_window(question, '2025年', None, None,
                intent={**declaration, **options}, metric='线路费')
        single = declare(question)
        self.assertEqual(single['requestedMembers'], ['线路费'])
        with self.assertRaisesRegex(AnalysisError, 'componentQuote'):
            declare(question, componentQuotas=True)
        explicit = question + '专线和宽带用各自的额度单独编。'
        parts = declare(explicit, componentQuotas=True, componentQuote='专线和宽带用各自的额度单独编')
        self.assertTrue(parts['componentQuotas'])
        self.assertFalse(parts.get('requestedMembers'))
        self.assertFalse(declare(question, scope='SELECTED_MEMBERS').get('requestedMembers'))
        parent = self.facts({'线路费':[9,1]+[0]*10})
        children = self.facts({'专线':[9]+[0]*11, '宽带':[0,1]+[0]*10})
        children[0]['value'] = '100'
        children[13]['value'] = '1100'
        _, total_table, _ = self.calculate(parent, window=single, method='HISTORY_SHARE')
        self.assertEqual(Decimal(total_table[0]['rows'][0]['values']['m1']), 1080)
        _, child_table, proof = self.calculate(children, window=parts, method='HISTORY_SHARE')
        child_table[0]['allocationEvidence'] = proof
        self.assertEqual(proof['annualMembers'], 2)
        self.assertFalse(verified_plan({'derivedValues': child_table}, single))
        with self.assertRaises(AnalysisError):
            self.calculate(children, window=single, method='HISTORY_SHARE')
        with self.assertRaisesRegex(AnalysisError, '单独选择'):
            self.calculate(parent + children, window=single, method='HISTORY_SHARE')

    def test_serialized_history_periods_require_evidence_for_each_window(self):
        from analysis_extension.allocation_evidence import declared_months
        question = '参考2025年全年和2026年前11个月的实际。'
        expected = declared_months(['2025年全年', '2026年前11个月'], question)
        yearly = declared_months('2025年全年逐月', '查2025年全年逐月实际。')
        self.assertEqual(yearly, declared_months('2025年全年', question))
        self.assertEqual(declared_months('["2025年全年", "2026年前11个月"]', question), expected)
        with self.assertRaises(AnalysisError):
            declared_months('["2024年", "2026年前11个月"]', question)

    def test_redeclared_actual_scene_is_not_a_version_override_for_empty_history(self):
        question = '将2027年预算按2025年实际占比分月，历史为空时给建议。'
        declaration = {'plans':[{'id':'p', 'method':'HISTORY_SHARE', 'userQuote':'按2025年实际占比分月'}]}
        for label, scene in [('MD_SCENE','ACTUAL'), ('情景','实际'), ('本期情景','实际数')]:
            with self.subTest(label=label):
                window = task_allocation_window(question, '2025年', None, None,
                    intent={**declaration, 'historyDimensions':{label:scene}})
                self.assertEqual(window['historyDimensions'], {})
                _, _, proof = self.calculate(self.facts({'通信费':['NO_DATA']*12}), window=window, method='HISTORY_SHARE')
                self.assertEqual(proof['historyBasis'], {'通信费':'NO_DATA'})
        with self.assertRaisesRegex(AnalysisError, 'historyScenario'):
            task_allocation_window(question, '2025年', None, None,
                intent={**declaration,'historyDimensions':{'情景':'预算数'}})

    def test_multi_year_aggregation_distinguishes_weights_from_unequal_annual_totals(self):
        from analysis_extension.budget_allocation import historical_month_weights
        observed = {'2030Y0001':900, '2030Y0002':100, '2031Y0001':1, '2031Y0002':9}
        targets = ['2032Y0001','2032Y0002']
        self.assertEqual(list(historical_month_weights(observed, targets).values()), [901,109])
        weights = historical_month_weights(observed, targets, combination='YEAR_SHARES', year_weights={'2030':1,'2031':3})
        self.assertEqual(list(weights.values()), [Decimal('1.2'),Decimal('2.8')])

    def test_a_retained_published_plan_fulfils_its_own_historical_comparison_operand(self):
        prior = {'analysisRef': 'previous', 'outputRef': 'monthly'}
        window = task_allocation_window('保留历史版，再按每月等额编制一版。', None, None, self.window,
            intent={'plans':[{'id':'old', 'method':'HISTORY_SHARE', 'userQuote':'保留历史版'},
                             {'id':'new', 'method':'GUIDED', 'userQuote':'每月等额'}]})
        comparison = {**prior, 'verifiedHistoricalBaseline':True, 'historyPeriod':window['quote']}
        proof = {'historyPeriod':window['quote'], 'annualScopes':{'fee':'quota'}, 'method':'GUIDED',
                 'planId':'new', 'places':0, 'comparison':comparison}
        artifact = {'derivedValues':[{'allocationEvidence':proof}]}
        self.assertTrue(verified_plan(artifact, window, [prior]))
        self.assertFalse(verified_plan(artifact, window, [{'analysisRef':'other', 'outputRef':'monthly'}]))
        proof['comparison'] = {**comparison, 'verifiedHistoricalBaseline':False}
        self.assertFalse(verified_plan(artifact, window, [prior]))
        proof['comparison'] = {**comparison, 'historyPeriod':'2030年'}
        self.assertFalse(verified_plan(artifact, window, [prior]))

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

    def test_single_metric_quota_and_each_actual_year_have_distinct_ready_queries(self):
        from analysis_extension.allocation_material import named_plan_requests
        question = '甲单位参照2023年和2025年实际，把2027年服务费预算分到各月。'
        intent = {'metric':'服务费', 'population':'甲单位'}
        window = task_allocation_window(question, ['2023年', '2025年'], None, None,
            intent={'plans':[{'id':'one','method':'GUIDED','userQuote':'分到各月'}], 'quotaYear':'2027'})
        annual, first, second = named_plan_requests(question, window, intent)
        for query, year in ((annual,2027), (first,2023), (second,2025)):
            self.assertEqual(query['scope']['periodRequest']['start']['year'], year)
            self.assertEqual(query['intentDraft']['targets'][0]['businessPhrases'], [{'text':'服务费'}])
        self.assertEqual(annual['scope']['periodRequest']['kind'], 'PERIOD')
        self.assertEqual(first['scope']['periodRequest']['end'], {'type':'MONTH','year':2023,'period':12})
        self.assertEqual(second['scope']['periodRequest']['kind'], 'RANGE')
        self.assertEqual(len(named_plan_requests(question, {**window,'componentQuotas':True}, intent)),1)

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
        from analysis_extension.allocation_evidence import equal_months
        intent = {'plans':[{'id':'new','method':'GUIDED','userQuote':'按每月等额发生分摊','equalMonths': True}]}
        chosen = task_allocation_window(question, None, None, prior, intent=intent)
        self.assertTrue(equal_months(chosen, 'new'))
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

    def test_history_recovery_uses_declared_periods_and_rejects_an_unselected_year(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from analysis_extension.allocation_material import recover_history
        window = {'periods': ['2026Y0001'], 'quote': '2026年1月'}
        service = SimpleNamespace(turn=SimpleNamespace(state={'request': '沿用选好的参考期。',
                                                              'allocationHistory': window}))
        spec = {'annualPeriod': '2027N0001', 'annualScenario': 'BUDGET', 'historyScenario': 'ACTUAL',
                'memberDimension': 'cost', 'members': ['话费']}
        rows = self.facts({'话费': [2] * 12})
        with patch('analysis_extension.allocation_material.actual_inputs', new=AsyncMock(return_value={'actualCount': 1})) as read:
            self.assertEqual(asyncio.run(recover_history(service, spec, window, rows)), {'actualCount': 1})
            self.assertIsNone(asyncio.run(recover_history(service, spec, {**window, 'periods':['2025Y0001']}, rows)))
            read.assert_awaited_once()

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
        intent = {'plans':[{'id':'mixed','method':'GUIDED','userQuote':'给我月度预算建议数'}],
                  'shareMembers':['电话费']}
        window = task_allocation_window(question, '2025年全年', None, None, intent=intent)
        self.assertEqual(window['quotaYear'], '2027')
        self.assertEqual(window['shareMembers'], ['电话费'])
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
            intent = {'plans':[{'id':'mixed','method':'GUIDED','userQuote':'维护费在6月和12月各确认一半'}]}
            window = task_allocation_window(question, '2025年全年', None, None, intent=intent)
            with self.subTest(remaining=remaining):
                basis, output, proof = self.calculate(actual, [rule], window, method='GUIDED')
                self.assertEqual((basis['method'], proof['method']), ('GUIDED', 'GUIDED'))
                self.assertEqual(proof['historyPositions'], 12)
                self.assertEqual([Decimal(r['values']['m2']) for r in output[0]['rows']],
                                 [Decimal(600) * i for i in rule['weights']])
                self.assertEqual(Decimal(output[0]['rows'][-1]['values']['m1']), 650)
                with self.assertRaisesRegex(AnalysisError, 'planId'):
                    verify_allocation({**basis, 'method':'HISTORY_SHARE'}, window, actual, output)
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

    def calculate(self, inputs, rules=(), window=None, method='GUIDED', missing_month_weight=None, plan_id=None):
        window = window or self.window
        members = [r['dimensions']['cost'] for r in inputs if r['dimensions']['MD_SCENE'] == 'BUDGET']
        spec = {'annualPeriod': '2027N0001', 'annualScenario': 'BUDGET', 'members': members,
                'memberDimension': 'cost', 'historyScenario': 'ACTUAL', 'method': method,
                'places': 0, 'rules': list(rules)}
        if plan_id is not None:
            spec['planId'] = plan_id
        if missing_month_weight:
            spec['missingMonthWeight'] = missing_month_weight
        basis, code = compile_plan(spec, window, inputs)
        by_ref = {r['ref']: r for r in inputs}
        outputs = products(evaluate(code, inputs, None), by_ref, list(by_ref), 'org', 'run')
        return basis, outputs, verify_allocation(basis, window, inputs, outputs)

    def test_monthly_plan_uses_confirmed_member_captions_and_quota_year(self):
        from analysis_extension.allocation_evidence import allocation_review_evidence, plan_values
        inputs = self.facts({'S1': [3] * 12, 'S2': [1] * 12})
        captions = {'S1': '支持服务', 'S2': '设备巡检'}
        for row in inputs:
            row['dimensionNames']['cost'] = captions[row['dimensions']['cost']]
        basis, wide, _ = self.calculate(inputs, method='HISTORY_SHARE')
        wide_columns = basis['columns']
        table = deepcopy(wide[0])
        columns = {'member': 'service', 'period': 'month', 'amount': 'amount'}
        table['columns'] = [{'name': field, 'type': 'DECIMAL_STRING' if field == 'amount' else 'STRING'}
                            for field in columns.values()]
        table['rows'] = [{'values': {'service': captions[member], 'month': f'{index}月',
                                    'amount': row['values'][key]}}
                         for index, row in enumerate(wide[0]['rows'], 1)
                         for member, key in basis['columns']['memberColumns'].items()]
        basis = {**basis, 'columns': columns}
        proof = verify_allocation(basis, self.window, inputs, [table])
        table['allocationEvidence'] = proof
        expected = plan_values(wide[0], wide_columns, captions)
        self.assertEqual(plan_values(table, columns, captions), expected)
        review = allocation_review_evidence(table, {'pythonRuns': [{'runRef': table['pythonRunRef'], 'inputRecords': inputs}]})
        self.assertEqual({Decimal(v['difference']) for v in review['annualTotals']}, {Decimal(0)})
        first = table['rows'][0]['values']
        for label, date, reason in [('其他业务', '1月', '唯一'), ('S1', '2月', '多次'),
                                    ('S1', '2028年1月', '月份'), ('S1', '13月', '逐月')]:
            with self.subTest(label=label, date=date), self.assertRaisesRegex(AnalysisError, reason):
                first.update(service=label, month=date)
                verify_allocation(basis, self.window, inputs, [table])
        first.update(service='同名', month='1月')
        for source in inputs:
            source['dimensionNames']['cost'] = '同名'
        with self.assertRaisesRegex(AnalysisError, '唯一'):
            verify_allocation(basis, self.window, inputs, [table])
        first.update(service='S1', month='1月')
        with self.assertRaisesRegex(AnalysisError, '逐月'):
            plan_values(table, columns, captions, coordinates={'quotaYears':['2027','2028'], 'memberNames':captions})

    def test_history_rule_for_individual_members_cannot_name_the_form_parent(self):
        from analysis_extension.allocation_evidence import declared_allocation_intent
        question = '将平台服务的各项额度分月，参考历史，其中巡检按上年占比。'
        plan = {'plans': [{'id': 'p', 'method': 'GUIDED', 'userQuote': '参考历史'}],
                'scope': 'FORM_COMPONENTS', 'componentQuote': '各项额度分月', 'componentQuotas': True}
        for field in ('historyMembers', 'shareMembers'):
            with self.subTest(field=field), self.assertRaises(AnalysisError) as error:
                declared_allocation_intent(question, {**plan, field: ['平台服务']}, {}, metric='平台服务')
            self.assertEqual(error.exception.details['field'], 'allocationIntent.' + field)
            self.assertFalse(error.exception.details['requiresSourceQuery'])
        selected = declared_allocation_intent(question, {**plan, 'shareMembers': ['巡检']}, {}, metric='平台服务')
        self.assertEqual((selected['componentRoot'], selected['shareMembers']), ('平台服务', ['巡检']))
        parent = declared_allocation_intent('将平台服务分月，参考历史。', {**plan, 'componentQuotas': False,
                'componentQuote': '', 'historyMembers': ['平台服务']}, {}, metric='平台服务')
        self.assertEqual(parent['historyMembers'], ['平台服务'])

    def test_review_reproduces_each_month_with_the_declared_weight_denominator(self):
        from analysis_extension.allocation_evidence import allocation_review_evidence
        from analysis_extension.review_business_markdown import render_business_markdown
        rows = self.facts({'维护费':[10, 20, 30], '包年费':[12, 24, 36]})
        window = {**self.window, 'periods':self.months[:3]}
        window.pop('requiredMethod', None)
        basis, outputs, proof = self.calculate(rows, [{'member':'包年费', 'weights':[1]*12}],
                                              window=window, missing_month_weight='OBSERVED_MEAN')
        plan = {**outputs[0], 'allocationEvidence':proof}
        run = {'runRef':plan['pythonRunRef'], 'inputRecords':rows, 'allocation':basis}
        def check():
            evidence = allocation_review_evidence(plan, {'pythonRuns':[run]})
            return evidence, {r['member']: r.get('historyWeightCheck') for r in evidence['annualTotals']}
        evidence, by_member = check()
        share = by_member['维护费']
        self.assertEqual(share['matchedMonths'], 12)
        self.assertEqual([Decimal(share[key]) for key in ('totalWeight','exampleWeight','exampleAmount')], [240,10,50])
        self.assertEqual(Decimal(share['observedTotals'][self.months[0][:4]]), 60)
        self.assertIsNone(by_member['包年费'])
        document = render_business_markdown({'derived':[{**plan,'allocationEvidence':evidence}]}, {})
        self.assertIn('历史权重逐月复算', document)
        self.assertIn('缺月用该年已观察月均权重', document)
        self.assertIn('全年权重合计', document)

        column = basis['columns']['memberColumns']['维护费']
        for i, change in ((0, 1), (1, -1)):
            values = plan['rows'][i]['values']
            values[column] = str(Decimal(values[column]) + change)
        changed, members = check()
        self.assertEqual(Decimal(next(r['difference'] for r in changed['annualTotals'] if r['member']=='维护费')), 0)
        self.assertIsNone(members['维护费'])

    def test_review_compares_the_twelve_delivered_values_to_the_original_annual_amount(self):
        from analysis_extension.allocation_evidence import allocation_review_evidence
        from analysis_extension.review_business_markdown import render_business_markdown
        rows = self.facts({'服务费': [3] * 12})
        basis, outputs, proof = self.calculate(rows, method='HISTORY_SHARE')
        plan = {**outputs[0], 'allocationEvidence': proof}
        artifact = {'pythonRuns': [{'runRef': plan['pythonRunRef'], 'inputRecords': rows}]}
        different_quota = {**rows[0], 'value': '1200.01'}
        self.assertNotIn('annualTotals', allocation_review_evidence(plan, {'facts': [different_quota]}))
        proof_view = allocation_review_evidence(plan, artifact)
        total, = proof_view['annualTotals']
        self.assertEqual((total['member'], total['unit'], total['year']), ('服务费', '元', '2027'))
        self.assertEqual([Decimal(total[key]) for key in ('quota', 'monthlyTotal', 'difference')], [1200, 1200, 0])
        markdown = render_business_markdown({'derived': [{**plan, 'allocationEvidence': proof_view}]}, {})
        self.assertIn('来源额度 | 十二个月合计 | 合计减额度', markdown)
        self.assertIn('| 服务费 | 2027 | 元 |', markdown)

        plan['rows'][0]['values']['m1'] = str(Decimal(plan['rows'][0]['values']['m1']) + Decimal('0.03'))
        changed, = allocation_review_evidence(plan, artifact)['annualTotals']
        self.assertEqual(Decimal(changed['difference']), Decimal('0.03'))
        with self.assertRaisesRegex(AnalysisError, '合计等于来源年度额度'):
            verify_allocation(basis, self.window, rows, [plan])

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
        intent = {'plans':[{'id':'strict','method':'HISTORY_SHARE','userQuote':'逐月实际占比'}]}
        for period in (None, '2025年全年逐月实际'):
            window = task_allocation_window(question, period, None, None, question[:-1], intent)
            self.assertEqual((window['requiredMethod'],window['quotaYear'],window['periods']),
                             ('HISTORY_SHARE','2027',self.months))
        guided = '参考2025年全年实际支出，结合业务安排把年度预算分到12个月，和上一版按历史占比的方案比较。'
        self.assertNotIn('requiredMethod', task_allocation_window(guided, None, None, None, '历史占比'))
        with self.assertRaises(AnalysisError):
            task_allocation_window(guided, None, None, None, '按当前的支出权重')

    def test_spending_profile_can_set_monthly_weights_or_inform_a_business_plan(self):
        quote = '按各项费用在2025年全年的实际支出节奏'
        question = f'编2027年月度预算，先查各分项年度额度，再{quote}，给我一版1—12月的建议数。'
        intent = {'plans':[{'id':'history','method':'HISTORY_SHARE','userQuote':quote}]}
        window = task_allocation_window(question, None, None, None, quote, intent)
        self.assertEqual((window['requiredMethod'],window['componentQuotas'],window['quotaYear']), ('HISTORY_SHARE',True,'2027'))
        guided = question.replace('再' + quote, '参考2025年全年的实际支出节奏，按今年合同约定的月份付款')
        self.assertNotIn('requiredMethod', task_allocation_window(guided, None, None, None, '实际支出节奏'))
        with self.assertRaises(AnalysisError):
            task_allocation_window(guided, None, None, None, '完全按历史支出分配')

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
            intent = {'plans':[{'id':'share','method':'HISTORY_SHARE','userQuote':'按各月占比分配'}]}
            window = task_allocation_window(q, None, None, None, quote, intent)
            self.assertEqual((window['requiredMethod'],window['quotaYear'],window['periods']), ('HISTORY_SHARE','2027',self.months))
            rows = self.facts({'电话费': [1]*11+[11]})
            with self.assertRaisesRegex(AnalysisError, '实际占比不符'):
                self.calculate(rows, [{'member': '电话费', 'weights': [1]*12}], window=window, method='HISTORY_SHARE')
        for other in ('按各月合同金额占比分配', '不用按各月占比分配', '与上一版按各月占比的方案比较'):
            window = task_allocation_window(q.replace('按各月占比分配', other), None, None, None)
            self.assertNotIn('requiredMethod', window)

    def test_two_current_versions_require_two_proofs_for_the_same_quota(self):
        q = '把2027年年度额度分到12个月，给两版。第一版取2025年全年实际支出，按各月占比分配。第二版按月等额分摊。'
        intent = {'plans':[{'id':'share','method':'HISTORY_SHARE','userQuote':'按各月占比分配'},
                           {'id':'equal','method':'GUIDED','userQuote':'按月等额分摊','equalMonths':True}]}
        window = task_allocation_window(q, None, None, None, intent=intent)
        self.assertEqual(window['requiredMethods'], ['HISTORY_SHARE', 'GUIDED'])
        self.assertTrue(window['plans'][1]['equalMonths'])
        rows = self.facts({'电话费': [1]*11+[11]})
        _, historical, share = self.calculate(rows, window=window, method='HISTORY_SHARE', plan_id='share')
        guided_basis, business, guided = self.calculate(rows, window=window, method='GUIDED', plan_id='equal')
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
        _, _, empty = self.calculate(rows, window=window, method='HISTORY_SHARE', plan_id='share')
        self.assertEqual(empty['historyBasis'], {'电话费': 'ALL_ZERO'})
        self.assertFalse(passes(empty, empty))
        self.assertTrue(passes(empty, guided))

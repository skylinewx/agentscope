from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import json

from analysis_exact_cells_test import exact_fixture
from analysis_budget_batch_test import update
from analysis_extension.adapters.budget_v2 import catalog, receipt_from_capture
from analysis_extension.budget_preparation import batch_targets, metric_target
from analysis_extension.models import AnalysisError


def scenario_fixture(scene='ACTUAL', fallback_indices=(0, 1, 2, 3)):
    capture, receipt = exact_fixture()
    table = receipt['data']['stepResults'][0]['batchResults'][0]
    for index in fallback_indices:
        origin = table['cellOrigins'][index]
        anchor = deepcopy(origin['selectedDimensions'])
        origin['cellDimensions'] = anchor
        selected = {**anchor, 'MD_SCENE': scene}
        expression = 'MX_FINANCIAL_N[ZB_JE2' + ''.join(',' + key + '=' + json.dumps(value)
                       for key, value in sorted(selected.items())) + ']'
        proof = {'kind': 'BUDGET_CELL_SCENARIO_OVERRIDE', 'dimensionCode': 'MD_SCENE',
                 'fromValue': 'BUDGET', 'toValue': scene, 'anchorDimensions': deepcopy(anchor),
                 'anchorExpression': origin['runtimeCellExp'], 'queryExpression': expression,
                 'formulaStatus': 'NO_TARGET_CELL'}
        origin.update(selectedDimensions=selected, scenarioFallback=proof, headers=['净利润', '预算数'])
        table['request']['cellTargets'][index]['dimensions'] = selected
        row = table['data']['cellResults'][index]
        row['dimensions'] = selected
        row['dimensionNames']['MD_SCENE'] = '实际数' if scene == 'ACTUAL' else scene
        fact = receipt['data']['resultSets'][index // 2]['rows'][index % 2]
        fact.update(dimensions=selected, cellExp=expression, title='净利润_' + scene)
    update(capture, receipt)
    return capture, receipt


class ScenarioFallbackTests(TestCase):
    def test_an_initial_budget_locator_accepts_a_later_verified_native_definition(self):
        from analysis_extension.budget_preparation import _scenario_structure
        cell = {'dimensions': {'MD_SCENE': 'ACTUAL'}, 'formulaStructure': {'status': 'PARSED', 'expression': 'B1+B2'}}
        self.assertTrue(_scenario_structure(cell, {'MD_SCENE': 'BUDGET'}, 'ACTUAL'))
        self.assertFalse(_scenario_structure(cell, {}, 'FORECAST'))
        cell['formulaStructure'] = {'status': 'SOURCE_VALUE'}
        self.assertFalse(_scenario_structure(cell, {}, 'ACTUAL'))
        cell['formulaStructure']['scenarioSource'] = {
            'templateScenario': 'BUDGET', 'valueScenario': 'ACTUAL', 'templateObservationId': 'confirmed'}
        self.assertTrue(_scenario_structure(cell, {}, 'ACTUAL'))
        self.assertFalse(_scenario_structure(cell, {}, 'FORECAST'))

    def test_item_variance_uses_signed_source_amounts_and_preserves_missing_rows(self):
        from analysis_extension.report_markdown import catalog as charts, compile_source
        from analysis_extension.document_data import compile_datasets
        facts = []
        for item, budget, actual in [('收入', '700000000', '700000000'), ('成本', '90.25', '80'),
                                      ('营业利润', '10', '25.75'), ('财务费用', None, None), ('其他', '0', '0.01')]:
            for scene, value in [('BUDGET', budget), ('ACTUAL', actual)]:
                facts.append({'factId': item + scene, 'bindingRef': 'statement', 'sourceContextId': 'snapshot',
                    'modelCode': 'finance', 'measureCode': 'amount', 'period': '2026', 'unit': '元', 'scale': '1',
                    'dimensions': {'MD_SCENE': scene, 'account': item, 'org': 'A', 'MD_CURRENCY': 'CNY'},
                    'dimensionNames': {'account': item}, 'valueState': 'PRESENT' if value is not None else 'NO_VALUE',
                    'value': value})
        artifact = {'facts': facts, 'derivedValues': []}
        url, = charts(artifact, {})
        ref = charts(artifact, {})[url][1]
        sets, refs = compile_datasets(artifact, [{'key': 'items', 'valueRef': ref}])
        chart = sets['items']
        self.assertEqual(refs, {f['factId'] for f in facts})
        self.assertEqual((chart['changedCount'], chart['equalCount'], chart['missingCount']), (3, 1, 1))
        self.assertEqual([(r['values']['objectLabel'], r['values']['display']) for r in chart['rows']],
                         [('营业利润', '+15.75'), ('成本', '-10.25'), ('其他', '+0.01'), ('收入', '0'), ('财务费用', None)])
        page, _, used = compile_source(artifact, {'title': '项目执行', 'markdown': f'![项目差异]({url})'})
        self.assertEqual(used, [url])
        self.assertIn('data-visible-rows="3"', page)
        self.assertIn('查看全部 5 项', page)
        removed = {**artifact, 'facts': facts[:-1]}
        new_url, = charts(removed, {})
        self.assertNotEqual(new_url, url)
        data, _ = compile_datasets(removed, [{'key':'changed', 'valueRef':charts(removed, {})[new_url][1]}])
        unmatched = next(r['values'] for r in data['changed']['rows'] if r['values']['objectLabel'] == '其他')
        self.assertEqual((unmatched['value'], unmatched['actualState']), (None, 'NOT_QUERIED'))
        for field, value in [('unit', '万元'), ('bindingRef', 'other-form'), ('period', '2025'),
                             ('sourceContextId', 'other-snapshot'), ('dimensions', {**facts[0]['dimensions'], 'org': 'B'})]:
            with self.subTest(field=field):
                self.assertEqual(charts({**artifact, 'facts': [{**facts[0], field: value}, *facts[1:]]}, {}), {})
        duplicate = {**facts[0], 'factId': 'other-reading'}
        self.assertEqual(charts({**artifact, 'facts': [*facts, duplicate]}, {}), {})
        self.assertEqual(charts({**artifact, 'facts': [f for f in facts if f['dimensions']['MD_SCENE'] == 'BUDGET']}, {}), {})
        self.assertEqual(charts({**artifact, 'facts': facts[:2]}, {}), {})
        for role in ('STRUCTURE', 'REFERENCE'):
            groups = [{'role': role, 'complete': True, 'factRefs': [f['factId'] for f in facts]}]
            self.assertEqual(charts({**artifact, 'scope': {'inputGroups': groups}}, {}), {})
        plain, _, used = compile_source(artifact, {'title': '明细', 'markdown': '| 项目 | 说明 |\n|---|---|\n| 成本 | 已核对 |'})
        self.assertEqual(used, [])
        self.assertIn('<table>', plain)
        self.assertNotIn('data-markdown-comparison=', plain)

    def test_verified_actual_pair_charts_source_amounts_and_rejects_other_scenarios_or_grains(self):
        from analysis_extension.document_data import compile_datasets
        from analysis_extension.report_markdown import catalog as chart_catalog
        capture, _ = scenario_fixture(fallback_indices=(0, 1))
        actual = catalog(capture)[0]
        base = {**deepcopy(actual), 'factId': 'base', 'dimensions': {**actual['dimensions'], 'MD_SCENE': 'BUDGET'},
                'value': '100', 'valueState': 'PRESENT'}
        actual.update(value='90', valueState='PRESENT')
        derived = {'operator': 'ARITHMETIC', 'derivedId': 'diff', 'calculationValidation': 'PASS',
                   'inputRefs': [actual['factId'], 'base'], 'value': '-10'}
        artifact = {'facts': [actual, base], 'derivedValues': [derived]}
        self.assertIn('charts/diff.svg', chart_catalog(artifact, {}))
        data, _ = compile_datasets(artifact, [{'key': 'pair', 'valueRef': 'diff'}])
        self.assertEqual([(r['values']['objectLabel'], r['values']['value']) for r in data['pair']['rows']],
                         [('预算数', '100'), ('实际数', '90')])
        artifact['scope'] = {'inputGroups': [{'role': role, 'complete': True, 'factRefs': [ref]} for role, ref in
                                             [('PRIMARY', actual['factId']), ('REFERENCE', 'base')]]}
        self.assertEqual(list(chart_catalog(artifact, {})), ['charts/diff.svg'])
        artifact['derivedValues'] = [{'operator': 'PYTHON', 'derivedId': 'computed', 'outputKind': 'SCALAR',
                                      'calculationValidation': 'PASS', 'inputRefs': [actual['factId'], 'base']}]
        url, = chart_catalog(artifact, {})
        ref = chart_catalog(artifact, {})[url][1]
        source_data, used = compile_datasets(artifact, [{'key': 'pair', 'valueRef': ref}])
        self.assertEqual(used, {'base', actual['factId']})
        self.assertEqual(source_data['pair']['rows'][0]['values'], data['pair']['rows'][0]['values'])
        incomplete = deepcopy(artifact)
        incomplete['scope']['inputGroups'][0]['complete'] = False
        self.assertEqual(chart_catalog(incomplete, {}), {})
        ambiguous = deepcopy(artifact)
        ambiguous['scope']['inputGroups'][0]['factRefs'].append('another')
        self.assertEqual(chart_catalog(ambiguous, {}), {})
        for dimension, value in [('MD_SCENE', '1EMACTUAL'), ('DATATIME', '2025N0001')]:
            altered = deepcopy(artifact)
            altered['facts'][0]['dimensions'][dimension] = value
            self.assertEqual(chart_catalog(altered, {}), {})

    def test_formula_roots_supply_the_same_source_amounts_to_the_chart_and_chat(self):
        from analysis_extension.document_data import compile_datasets
        from analysis_extension.render_evidence import conclusion_excerpt
        from analysis_extension.report_markdown import catalog as chart_catalog
        shared = {'bindingRef': 'statement', 'sourceContextId': 'snapshot', 'period': '2026',
                  'modelCode': 'finance', 'measureCode': 'amount', 'valueState': 'PRESENT'}
        budget, actual = [
            {**shared, 'factId': scene, 'dimensions': {'MD_SCENE': scene, 'MD_CURRENCY': 'CNY', 'account': 'profit'},
             'value': value} for scene, value in [('BUDGET', '1000.00'), ('ACTUAL', '800.00')]]
        actual.update(expression='finance[amount,scene="ACTUAL"]', unit='元', scale='1')
        checks = [{'operator': 'FORMULA_CHECK', 'derivedId': 'check-' + f['factId'],
                   'formulaTrace': {'targetFactRef': f['factId']}} for f in (actual, budget)]
        paragraph = '利润预算 1,000.00 元，实际 800 元，完成率 **80%**。'
        artifact = {'facts': [actual, budget], 'derivedValues': checks,
                    'freeDocument': {'markdown': '口径按年报。\n\n## 执行回顾\n\n' + paragraph}}
        (kind, ref, _), = chart_catalog(artifact, {}).values()
        self.assertEqual(kind, 'comparison')
        data, used = compile_datasets(artifact, [{'key': 'profit', 'valueRef': ref}])
        self.assertEqual(used, {'BUDGET', 'ACTUAL'})
        self.assertEqual([(r['values']['objectLabel'], r['values']['value'], r['values']['unit'])
                          for r in data['profit']['rows']], [('预算数', '1000.00', '元'), ('实际数', '800.00', '元')])
        self.assertNotIn('unit', budget)
        self.assertEqual(conclusion_excerpt(artifact), paragraph)
        two_subjects = {**artifact, 'scope': {'inputGroups': [
            {'role': 'PRIMARY', 'complete': True, 'factRefs': [f['factId']]} for f in (actual, budget)]}}
        self.assertEqual(chart_catalog(two_subjects, {}), chart_catalog(artifact, {}))
        for change in ({'measureCode': 'quantity'}, {'unit': '万元'}, {'valueState': 'NO_VALUE', 'value': None},
                       {'dimensions': {**budget['dimensions'], 'MD_CURRENCY': 'USD'}},
                       {'sourceContextId': 'different'}, {'expression': 'other[amount,scene="BUDGET"]'}):
            with self.subTest(change=change):
                different = {**artifact, 'facts': [actual, {**budget, **change}]}
                self.assertEqual(chart_catalog(different, {}), {})
                self.assertEqual(conclusion_excerpt(different), '')
        ambiguous = {**artifact, 'derivedValues': checks + [
            {'operator': 'FORMULA_CHECK', 'derivedId': 'third', 'formulaTrace': {'targetFactRef': 'another'}}]}
        self.assertEqual(chart_catalog(ambiguous, {}), {})

    def test_detailed_comparison_materials_preserve_amount_only_queries(self):
        from analysis_extension.material_plan import DEFAULT, budget_comparison_materials
        self.assertEqual(budget_comparison_materials(DEFAULT, 'DIRECT', '本年预算完成率'), DEFAULT)
        for refresh in (True, False):
            for question in ('本年预实对比', '比较两家单位一季度与二季度的金额并画图'):
                self.assertEqual(budget_comparison_materials(DEFAULT, 'ANALYSIS', question, source_queries=refresh), DEFAULT)
            self.assertEqual(budget_comparison_materials(DEFAULT,'REPORT','比较两家单位的费用并解释差额构成',
                             source_queries=refresh)[0]['kinds'], ['VALUES','FORMULAS'])
        plan = [*DEFAULT, {'role': 'REFERENCE', 'kinds': ['VALUES']}]
        for question in ('利润的预算完成情况', '费用预算的完成程度'):
            self.assertTrue(all(item['kinds'] == ['VALUES', 'FORMULAS']
                                for item in budget_comparison_materials(plan, 'ANALYSIS', question)))
        for question in ('只看完成率，分析预算完成情况', '分析预算编制任务的完成情况'):
            self.assertEqual(budget_comparison_materials(plan, 'ANALYSIS', question), plan)
        self.assertEqual(budget_comparison_materials(DEFAULT, 'ANALYSIS', '按部门统计费用'), DEFAULT)

    def test_existing_values_can_supply_a_comparison_chart_without_component_inputs(self):
        from analysis_extension.material_plan import DEFAULT, budget_comparison_materials
        amounts = '用上一次分析保存的预算和实际数，给出累计差额、执行率和逐月对比图。'
        components = '用已保存的数，对比预算和实际，分析差额的构成。'
        self.assertEqual(budget_comparison_materials(DEFAULT, 'REPORT', amounts, source_queries=False), DEFAULT)
        self.assertEqual(budget_comparison_materials(DEFAULT, 'REPORT', components, source_queries=False)[0]['kinds'],
                         ['VALUES', 'FORMULAS'])
        explicit = [{'role': 'PRIMARY', 'kinds': ['VALUES', 'FORMULAS']}]
        self.assertEqual(budget_comparison_materials(explicit, 'REPORT', amounts, source_queries=False), explicit)
    def test_monthly_plan_ranking_uses_amounts_and_preserves_requested_composition(self):
        from analysis_extension.material_plan import budget_comparison_materials, DEFAULT
        question = '比较两版逐月预算，绝对变动最大的是哪一项、哪个月？'
        self.assertEqual(budget_comparison_materials(DEFAULT,'ANALYSIS',question,allocation=True), DEFAULT)
        for wording in (question+'再核对这项费用的构成。','按分项分析为何变化。'):
            self.assertIn('FORMULAS',budget_comparison_materials(DEFAULT,'ANALYSIS',wording,allocation=True)[0]['kinds'])
        explicit = [{'role':'PRIMARY','kinds':['VALUES','FORMULAS']}]
        self.assertEqual(budget_comparison_materials(explicit,'REPORT',question,allocation=True), explicit)

    def test_exact_values_and_material_requests_retain_each_target_scenario(self):
        for scene in ('ACTUAL', 'FORECAST', '1EMACTUAL'):
            capture, receipt = scenario_fixture(scene)
            receipt_from_capture(capture)
            facts = catalog(capture)
            self.assertEqual(len(facts), 4)
            for fact in facts:
                self.assertEqual(fact['dimensions']['MD_SCENE'], scene)
                self.assertEqual(fact['dimensions']['DATATIME'], '2026N0001')
                self.assertEqual(fact['formulaStatus'], 'NOT_CAPTURED')
                self.assertNotIn('预算', fact['label'])
                self.assertIn('MD_SCENE="' + scene + '"', fact['expression'])
            origin = receipt['data']['stepResults'][0]['batchResults'][0]['cellOrigins'][0]
            target = metric_target(capture, receipt, origin)
            self.assertEqual(target['budgetFormulaScenario'], scene)
            self.assertEqual(target['query']['targetDimensions']['MD_SCENE'], scene)

    def test_forged_period_anchor_or_unconfirmed_scene_is_rejected(self):
        for change in ('anchor', 'period', 'scene', 'formula'):
            capture, receipt = scenario_fixture()
            table = receipt['data']['stepResults'][0]['batchResults'][0]
            origin = table['cellOrigins'][0]
            if change == 'anchor': origin['cellDimensions']['MD_SCENE'] = 'FORECAST'
            if change == 'period': origin['scenarioFallback']['anchorDimensions']['DATATIME'] = '2025N0001'
            if change == 'scene': table['data']['cellResults'][0]['dimensions'] = {**table['data']['cellResults'][0]['dimensions'], 'MD_SCENE': 'BUDGET'}
            if change == 'formula': origin['scenarioFallback']['formulaStatus'] = 'COMPLETE'
            update(capture, receipt)
            with self.subTest(change=change), self.assertRaises(AnalysisError):
                catalog(capture)

    def test_automatic_formula_preparation_includes_forecast_and_keeps_direct_targets_distinct(self):
        service = SimpleNamespace(sources=SimpleNamespace(for_capture=Mock(return_value=SimpleNamespace(adapter_id='budget-v2'))))
        capture, _ = scenario_fixture('FORECAST')
        forecast = batch_targets(service, capture)
        self.assertTrue(forecast)
        self.assertTrue(all(t['budgetFormulaScenario'] == 'FORECAST' for t in forecast))
        capture, _ = scenario_fixture()
        actual = batch_targets(service, capture)
        self.assertTrue(actual)
        self.assertTrue(all(t['query']['targetDimensions']['MD_SCENE'] == 'ACTUAL' for t in actual))
        capture, _ = scenario_fixture('FORECAST', fallback_indices=(0, 1))
        targets = batch_targets(service, capture)
        self.assertEqual({t['sourceSelection']['resultSetId']: t['budgetFormulaScenario'] for t in targets},
                         {'r0': 'FORECAST', 'r1': None})

    def test_value_only_forecast_receipt_requires_formula_preparation(self):
        from analysis_extension.formulas import trace_formula
        capture, _ = scenario_fixture('FORECAST')
        fact = catalog(capture)[0]
        trace = trace_formula([fact], fact['factId'])
        self.assertEqual(trace['status'], 'NO_FORMULA')
        self.assertIsNotNone(trace['recovery'])

    def test_changed_phrase_is_not_reintroduced_when_model_put_scenario_in_task_field(self):
        from analysis_extension.followup_scope import _confirmed_business_terms, prepare_request
        capture, receipt = exact_fixture()
        capture['request']['question'] = '久其集团2026年净利润预算'
        capture['request']['intentDraft'] = {'sharedConditions': [], 'targets': [{'businessPhrases': [
            {'text': '净利润', 'sourceText': '净利润'}, {'text': '预算', 'sourceText': '预算'}]}]}
        receipt['data']['resultSets'][0]['resolvedTerms'] = [{'term': '预算', 'dimensionCode': 'MD_SCENE'}]
        turn = SimpleNamespace(state={'request': '改看实际数，其余条件不变',
            'previousQueryIntent': {'task': '预算', 'metric': '净利润', 'period': '2026年'},
            'followupContext': {'mode': 'CONTINUE', 'changedFields': ['task']},
            'inheritedScope': {'captureRefs': [capture['captureRef']]}},
            service=SimpleNamespace(owner=None, store=SimpleNamespace(get_capture=Mock(return_value=capture)),
                sources=SimpleNamespace(for_capture=Mock(return_value=SimpleNamespace(raw_receipt=Mock(return_value=receipt))))))
        origin = {'originalToolName': 'execute_budget_query', 'resourceId': capture['resourceId']}
        with patch('analysis_extension.followup_scope._same_source', return_value=True), \
             patch('analysis_extension.followup_scope._inherited_tables', return_value=[]):
            self.assertEqual(_confirmed_business_terms(turn, origin, {'task'}), ['净利润'])
            request = prepare_request(turn, origin, {'purpose': 'QUERY', 'question': 'actual'})
            turn.state['followupContext']['changedFields'] = ['scenario']
            corrected_request = prepare_request(turn, origin, {'purpose': 'QUERY', 'question': 'actual'})
        self.assertNotIn('预算', request.get('contextText', ''))
        self.assertIn('净利润', request['contextText'])
        self.assertNotIn('预算', corrected_request.get('contextText', ''))
        capture['request']['intentDraft']['targets'][0]['businessPhrases'] = [
            {'text': '净利润预算', 'sourceText': '净利润预算', 'alternatives': [['净利润', '预算']]}]
        receipt['data']['resultSets'][0]['resolvedTerms'] = [
            {'term': '净利润', 'dimensionCode': 'MD_BUDACCOUNT'}, {'term': '预算', 'dimensionCode': 'MD_SCENE'}]
        turn.state['previousQueryIntent']['metric'] = '净利润预算'
        with patch('analysis_extension.followup_scope._same_source', return_value=True), \
             patch('analysis_extension.followup_scope._inherited_tables', return_value=[]):
            combined = prepare_request(turn, origin, {'purpose': 'QUERY'})
        self.assertIn('净利润', combined['contextText'])
        self.assertNotIn('预算', combined['contextText'])
        turn.state['previousQueryIntent']['metric'] = '净利润'
        capture['request']['intentDraft']['targets'][0]['businessPhrases'] = [
            {'text': '净利润', 'sourceText': '净利润'}, {'text': '预算', 'sourceText': '预算'}]
        capture['request']['question'] = '改看实际数，其余条件不变'
        capture['request']['contextText'] = '久其集团 净利润 2026年'
        capture['request']['intentDraft']['targets'][0]['businessPhrases'][1] = {'text': '实际数', 'sourceText': '实际数'}
        receipt['data']['resultSets'][0]['resolvedTerms'] = [{'term': '实际数', 'dimensionCode': 'MD_SCENE'}]
        turn.state['previousQueryIntent']['scenario'] = '实际数'
        turn.state['request'] = '分析这项实际净利润的构成'
        turn.state['followupContext']['changedFields'] = []
        with patch('analysis_extension.followup_scope._same_source', return_value=True), \
             patch('analysis_extension.followup_scope._inherited_tables', return_value=[]):
            third = prepare_request(turn, origin, {'purpose': 'PREPARE_MATERIALS'})
        self.assertNotIn('预算', third.get('contextText', ''))
        self.assertIn('实际数', third['contextText'])

    def test_misclassified_changed_field_releases_only_its_confirmed_dimension(self):
        from analysis_extension.dimension_scopes import changed_fields
        record = {'draft': {'dimensionHint': '情景', 'sourceText': '预算', 'selector': {'members': ['预算']}},
                  'bindings': [{'dimCode': 'MD_SCENE'}]}
        state = {'previousQueryIntent': {'task': '预算', 'metric': '净利润'},
                 'followupContext': {'changedFields': ['task']}, 'inheritedDimensionScopes': [record]}
        self.assertEqual(changed_fields(state), {'task', 'scenario'})
        state['previousQueryIntent']['task'] = '年度预算二上终版'
        self.assertEqual(changed_fields(state), {'task'})

    def test_empty_actual_query_does_not_call_it_a_budget_value_or_a_match_failure(self):
        from analysis_extension.query_empty_result import empty_query_answer
        evidence = {'sources': [{'source': {'businessQuery': {'purpose': 'QUERY', 'complete': True,
            'failureSummary': {'outcome': 'NO_DATA', 'matchDiagnostics': [{'rejectionCounts': {'DIFFERENT_MODEL': 10}}]}}},
            'facts': [{'valueState': 'NO_DATA'}]}]}
        from analysis_empty_delivery_fixtures import attach_empty_business_view
        attach_empty_business_view(evidence)
        answer = empty_query_answer(evidence)['answer']
        self.assertIn('合成利润表', answer)
        self.assertIn('| 情景 | 实际数 |', answer)
        self.assertIn('| 合成利润表 | 净利润 | 无数据 | 元 |', answer)
        self.assertNotIn('预算值', answer)
        self.assertNotIn('运行匹配记录', answer)

    def test_empty_scenario_analysis_is_terminal_only_for_complete_verified_fallbacks(self):
        from analysis_extension.query_empty_result import empty_scenario_analysis_answer
        evidence = {'sources': [{'source': {'businessQuery': {'purpose': 'PREPARE_MATERIALS', 'complete': True,
            'failureSummary': {'outcome': 'NO_DATA'}}}, 'facts': [{'valueState': 'NO_DATA',
            'formulaStatus': 'NO_TARGET_CELL', 'dimensions': {'MD_SCENE': 'ACTUAL'},
            'dimensionNames': {'MD_SCENE': '实际数'}}]}]}
        from analysis_empty_delivery_fixtures import attach_empty_business_view
        attach_empty_business_view(evidence)
        self.assertIn('合成利润表', empty_scenario_analysis_answer(evidence)['answer'])
        evidence['sources'][0]['source']['businessQuery']['purpose'] = 'QUERY'
        self.assertIsNotNone(empty_scenario_analysis_answer(evidence))
        for change in ('partial', 'present', 'formula', 'diagnostic'):
            altered = deepcopy(evidence); source = altered['sources'][0]
            if change == 'partial': source['source']['businessQuery']['complete'] = False
            if change == 'present': source['facts'][0]['valueState'] = 'PRESENT'
            if change == 'formula': source['facts'][0]['formulaStatus'] = 'COMPLETE'
            if change == 'diagnostic': source['diagnostic'] = {'code': 'INVALID_RECEIPT'}
            with self.subTest(change=change): self.assertIsNone(empty_scenario_analysis_answer(altered))

    def test_query_review_projection_preserves_fallback_formula_boundary_for_followups(self):
        from analysis_extension.review_materials import business_query_projection
        capture, receipt = scenario_fixture()
        for origin in receipt['data']['origins']:
            origin['scenarioFallback'] = {'kind': 'BUDGET_CELL_SCENARIO_OVERRIDE', 'formulaStatus': 'NO_TARGET_CELL'}
        _, facts, _ = business_query_projection(capture, receipt, {'businessQuery': {}})
        self.assertTrue(facts)
        self.assertTrue(all(fact.get('formulaStatus') == 'NO_TARGET_CELL' for fact in facts))
        for origin in receipt['data']['origins']:
            origin['scenarioFallback'].update(dimensionCode='MD_SCENE', fromValue='BUDGET', toValue='FORECAST')
        _, facts, _ = business_query_projection(capture, receipt, {'businessQuery': {}})
        self.assertTrue(all(fact.get('formulaStatus') == 'NOT_CAPTURED' and fact.get('scenarioAnchor') == 'BUDGET'
                            for fact in facts))

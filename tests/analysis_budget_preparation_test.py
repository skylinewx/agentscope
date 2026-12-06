"""预算分析的宿主准备入口，按来源绑定、目标、权限和用途核对。"""
from copy import deepcopy
import json
from unittest.mock import AsyncMock, patch

from analysis_fixtures import OWNER
from analysis_budget_batch_test import batch_fixture, update
from analysis_presentation_fixtures import PresentationCase
from analysis_extension.budget_preparation import batch_targets, boundary
from analysis_extension.models import AnalysisError
from analysis_extension.turn_completion import TurnCompletion


class BudgetPreparationTests(PresentationCase):
    def test_reselecting_one_month_replaces_only_generated_composition_checks(self):
        from analysis_extension.prepared_inputs import scoped_preparation_base

        original = {'objectiveRef': 'by-month', 'capability': 'DATA_COMPOSITION',
                    'sourceRef': 'actual', 'role': 'PRIMARY', 'factRefs': ['a1', 'a2']}
        chosen = {**original, 'dataPeriod': '2026年2月', 'factRefs': ['a2']}
        counterpart = {**chosen, 'objectiveRef': 'budget-detail', 'sourceRef': 'budget', 'factRefs': ['b2']}
        generated = {'taskId': 'prepared_formulas', 'operator': 'FORMULA_CHECK',
                     'targetRefs': ['root-a1', 'root-a2']}
        explicit = {'taskId': 'requested', 'operator': 'FORMULA_CHECK', 'targetRefs': ['root-a1']}
        base = {'computationIntent': {'objectives': [original]}, 'facts': [],
                'plan': {'preparedWorkIds': ['prepared_formulas', 'prepared_values'],
                         'workPlan': [generated, {'taskId': 'prepared_values'}, explicit],
                         'preparedOperationIds': ['old', 'keep'],
                         'operations': [{'id': name, 'operator': 'FORMULA_CHECK', 'inputRefs': [ref]}
                                        for name, ref in [('old', 'root-a1'), ('keep', 'root-a2')]]}}
        roots = {'root-a2', 'root-b2'}
        refreshed = scoped_preparation_base(base, roots, [], {}, [chosen, counterpart])
        self.assertEqual(refreshed['plan']['workPlan'], [explicit])
        self.assertEqual(refreshed['supersededPreparedChecks'], {'old'})
        marked = {**base, 'workRefs': [{'taskId': 'prepared_values'}]}
        self.assertIn({'taskId': 'prepared_values'}, scoped_preparation_base(
            marked, roots, [], {}, [chosen, counterpart])['plan']['workPlan'])
        self.assertIs(scoped_preparation_base(base, roots, [generated], {}, [chosen, counterpart]), base)

        for changes in (None, [], [{**chosen, 'sourceRef': 'different-source'}],
                        [{**chosen, 'role': 'REFERENCE'}], [{**chosen, 'factRefs': ['a3']}],
                        [{**chosen, 'factRefs': []}], [counterpart]):
            with self.subTest(changes=changes):
                self.assertIs(scoped_preparation_base(base, roots, [], {}, changes), base)
        selected_before = {**base, 'computationIntent': {'objectives': [{**original, 'dataPeriod': '2026年1月'}]}}
        self.assertIs(scoped_preparation_base(selected_before, roots, [], {}, [chosen]), selected_before)

    def test_investigation_can_select_months_after_comparing_its_frozen_input_groups(self):
        from analysis_extension.prepared_inputs import _composition_rows_refined

        group = {'sourceRef': 'observed', 'inputRef': 'in1', 'role': 'PRIMARY',
                 'complete': True, 'factRefs': ['january', 'february'], 'formulaFactRefs': ['root1']}
        reference = {**group, 'sourceRef': 'planned', 'inputRef': 'in2', 'role': 'REFERENCE',
                     'factRefs': ['budget1', 'budget2'], 'formulaFactRefs': []}
        base = {'scope': {'inputGroups': [group, reference]}}
        chosen = {'capability': 'DATA_COMPOSITION', 'objectiveRef': 'detail', 'sourceRef': 'observed',
                  'role': 'PRIMARY', 'dataPeriod': '2027年2月', 'factRefs': ['february']}
        budget = {**chosen, 'objectiveRef': 'budget-detail', 'sourceRef': 'planned',
                  'role': 'REFERENCE', 'factRefs': ['budget2']}
        self.assertTrue(_composition_rows_refined(base, [chosen, budget]))
        for goals in ([budget], [{**chosen, 'sourceRef': 'other'}], [{**chosen, 'role': 'REFERENCE'}],
                      [{**chosen, 'factRefs': ['budget2']}], [{**chosen, 'dataPeriod': None}]):
            with self.subTest(goals=goals):
                self.assertFalse(_composition_rows_refined(base, goals))
        self.assertFalse(_composition_rows_refined({'scope': {'inputGroups': [group, group]}}, [chosen]))
        self.assertFalse(_composition_rows_refined({'scope': {'inputGroups': [{**group, 'complete': False}]}}, [chosen]))

    async def test_formula_evidence_does_not_expand_adopted_population_statistics(self):
        from analysis_extension.source_views import register
        capture, selection, _, receipt = self.source(False)
        source = register(self.turn, {**selection, 'columnNames': ['metric1']})
        declared = await self.service.task(mode='ANALYSIS', goal='分析原值和构成', materials=[{'role': 'PRIMARY', 'kinds': ['VALUES']}],
            subjectSources=[{'sourceRef': source['sourceRef']}])
        input_ref = declared['subjectSources'][0]['inputRef']
        self.register_runner(capture, receipt)
        await self.service.task(mode='ANALYSIS', goal='分析原值和构成', materials=[{'role': 'PRIMARY', 'kinds': ['VALUES', 'FORMULAS']}],
            formulaSubjects=[{'MD_ORG': '07'}])
        built = await self.service.build(operations=[{'id': 'population-count', 'operator': 'COUNT',
            'select': {'inputRef': input_ref}}], requestKey='population-with-formula')
        artifact = self.store.get_analysis(OWNER, built['analysisRef'])
        group = artifact['scope']['inputGroups'][0]
        self.assertEqual(len(group['factRefs']), 2)
        self.assertTrue(group['formulaFactRefs'])
        count = next(item for item in artifact['derivedValues'] if item['derivedId'] == 'derived_population-count')
        self.assertEqual(count['value'], '2')
        self.assertEqual(count['calculationValidation'], 'PASS')
        self.assertTrue(any(item['operator'] == 'FORMULA_CHECK' for item in artifact['derivedValues']))

    async def test_formula_refresh_reads_exact_raw_value_and_keeps_failure_distinct_from_null(self):
        from analysis_extension.budget_preparation import form_selector
        from analysis_extension.adapters.budget_v2 import receipt_from_capture
        capture, selection, _, receipt = self.source(False)
        capture['numberFormat'] = 'grouped-dot'
        capture.pop('captureRef')
        ref = self.store.capture(OWNER, capture)
        capture = self.store.get_capture(OWNER, ref)
        selection['captureRef'] = ref
        target = batch_targets(self.service, capture, [{**selection, 'columnNames': ['metric1'], 'rowIndices': [0]}])[0]
        target.update(expectedValue='-8300.00', expectedValueType='DECIMAL_STRING')
        self.register_runner(capture, receipt, amounts={target['outer']['MD_ORG']: '"-8,300.00"'})
        refs, _ = await self.service.budget_preparation._fetch(self.turn, [target])
        form = self.store.get_capture(OWNER, refs[-1])
        result = receipt_from_capture(form)
        self.assertIsNotNone(form_selector(form, result, target))
        cell = result['data']['stepResults'][0]['formResults'][0]['cells'][0]
        for value, issue, expected, accepted in [('"-8,301.00"', None, '-8300.00', False),
                ('null', None, None, True), ('null', 'unavailable', None, False)]:
            with self.subTest(value=value, issue=issue):
                cell.update(rawValueJson=value, issue=issue)
                target['expectedValue'] = expected
                update(form, result)
                self.assertEqual(form_selector(form, result, target) is not None, accepted)

    def setUp(self):
        super().setUp()
        self.turn = TurnCompletion(self.service, {'turnKey': 'prepared', 'mode': 'ANALYSIS', 'materials': [{'role': 'PRIMARY', 'kinds': ['VALUES']}],
                                                   'request': '按实际分类汇总', 'failures': {}, 'buildRefs': []})
        self.service.turn = self.turn

    def source(self, aggregate=True):
        raw, selection, scope, receipt = batch_fixture(aggregate)
        ref = self.store.capture(OWNER, raw)
        selection = {**selection, 'captureRef': ref, 'role': 'PRIMARY'}
        return self.store.get_capture(OWNER, ref), selection, scope, receipt

    def register_runner(self, original, receipt, missing=(), amounts=None):
        self.turn.state['budgetFormCapabilities'] = {boundary(original, receipt): 'issued-capability'}
        table = receipt['data']['stepResults'][0]['batchResults'][0]
        async def execute(turn, capture, tool, arguments):
            self.assertEqual(tool, 'execute_semantic_plan')
            reply = deepcopy(receipt)
            reply['data'] = {'stepResults': []}
            for step in arguments['plan']['steps'][1:]:
                query = step['formQuery']
                self.assertEqual(step['capabilityId'], 'issued-capability')
                if step['id'] in missing:
                    continue
                metric = next(item for item in table['metrics'] if all(
                    query['targetDimensions'].get(key) == value for key, value in item['selectedDimensions'].items() if key != 'DATATIME'))
                context = deepcopy(metric['context'])
                context['effectiveDimensions'].update(query.get('dimensions', {}))
                if 'periodCode' in query:
                    context['period'] = context['effectiveDimensions']['DATATIME'] = query['periodCode']
                cell_dimensions = dict(metric['selectedDimensions'])
                if metric.get('periodBinding') == 'EXECUTION':
                    cell_dimensions['DATATIME'] = context['period']
                elif metric.get('periodBinding') == 'CELL':
                    cell_dimensions['DATATIME'] = query['targetDimensions']['DATATIME']
                expression = metric['cellExp'].replace('-0N', 'DATATIME="' + context['period'] + '"')
                if metric.get('periodBinding') == 'CELL':
                    expression = expression.replace('DATATIME="' + metric['selectedDimensions']['DATATIME'] + '"',
                                                    'DATATIME="' + cell_dimensions['DATATIME'] + '"')
                obs = 'input-' + step['id']
                cell = {'key': '1:1', 'row': 1, 'column': 1, 'modelCode': query['modelCode'], 'measureCode': metric['measureCode'],
                        'expression': expression,
                        'dimensions': cell_dimensions, 'headers': metric['headers'],
                        'rawValueJson': (amounts or {}).get(context['effectiveDimensions']['MD_ORG'], '99999'),
                        'formulaStructure': {'address': 'A1', 'status': 'SOURCE_VALUE', 'references': []}}
                form = {'status': 'VALUE_FOUND', 'runtime': {'context': context, 'observation': {'observationId': obs, 'entryType': 'INPUT_VO'}},
                        'visitedObservationIds': [query.get('observationId', obs), obs], 'cells': [cell],
                        'formulaGraph': {'targetKeys': ['1:1'], 'cellKeys': ['1:1'], 'complete': True, 'issues': []},
                        'preparation': {'targetCount': 1, 'targetKeysComplete': True, 'targetKeys': ['1:1'], 'varyingDimensions': []}}
                reply['data']['stepResults'].append({'stepId': step['id'], 'operation': 'FORM_VIEW_QUERY', 'formResults': [form]})
            raw = {**deepcopy(capture), 'request': arguments}
            update(raw, reply)
            return [self.store.capture(OWNER, raw)], None
        self.service.budget_preparation.runner = AsyncMock(side_effect=execute)
        return self.service.budget_preparation.runner

    async def test_values_analysis_uses_native_group_values_without_any_formula_samples(self):
        capture, selection, scope, receipt = self.source()
        runner = self.register_runner(capture, receipt)
        ready = await self.service.budget_preparation.after_query(self.turn, capture)
        self.assertIsNone(ready)
        result = await self.service.build([capture['captureRef']], [selection], scope, [], 'two-accounts')
        artifact = self.store.get_analysis(OWNER, result['analysisRef'])
        self.assertFalse(artifact.get('structureEvidence'))
        self.assertEqual(len(artifact['facts']), 4)
        self.assertNotIn('99999', [fact['value'] for fact in artifact['facts']])
        self.assertEqual(artifact['derivedValues'], [])
        runner.assert_not_awaited()

    async def test_unneeded_structure_failure_does_not_make_values_work_incomplete(self):
        capture, selection, scope, receipt = self.source()
        runner = self.register_runner(capture, receipt, missing=['form2'])
        await self.service.budget_preparation.after_query(self.turn, capture)
        built = await self.service.build([capture['captureRef']], [selection], scope, [], 'missing-sample')
        self.assertEqual(built['factCount'], 4)
        self.assertNotIn('inputPreparation', built)
        runner.assert_not_awaited()

    async def test_ordinary_query_does_not_start_structure_preparation(self):
        capture, _, _, receipt = self.source()
        runner = self.register_runner(capture, receipt)
        self.turn.state['mode'] = 'DIRECT'
        self.assertIsNone(await self.service.budget_preparation.after_query(self.turn, capture))
        runner.assert_not_awaited()

    async def test_subjects_are_scoped_by_selected_rows_not_sample_org(self):
        from analysis_extension.budget_preparation import formula_subjects
        capture, selection, scope, _ = self.source(False)
        self.turn.state.update(followupContext={'mode': 'CONTINUE'},
                               inheritedScope={'selections': [{**selection, 'columnNames': ['metric1'], 'rowIndices': [0]}]})
        target = formula_subjects(self.turn, [{'MD_ORG': '07'}])[0]
        self.assertEqual(target['query']['dimensions'], {'MD_ORG': '07'})
        self.assertEqual(target['outer']['MD_STAGE'], 'FINAL')
        self.assertNotIn('observationId', target['query'])
        with self.assertRaises(AnalysisError):
            formula_subjects(self.turn, [{'MD_ORG': '05'}])
        self.assertNotEqual(*[item['key'] for item in batch_targets(self.service, capture)])

    async def test_invalid_formula_subject_returns_only_selected_fact_candidates(self):
        from analysis_extension.budget_preparation import formula_subjects
        capture, selection, _, _ = self.source(False)
        self.turn.state.update(followupContext={'mode': 'CONTINUE'},
            inheritedScope={'selections': [{**selection, 'columnNames': ['metric1'], 'rowIndices': [0]}]})
        before = deepcopy(self.turn.state)
        for subject in ('展示名称', {'MD_ORG': '05'}):
            with self.assertRaises(AnalysisError) as caught:
                formula_subjects(self.turn, [subject])
            details = caught.exception.details
            self.assertEqual(caught.exception.code, 'PREPARATION_SUBJECT_NOT_UNIQUE')
            self.assertEqual(details['nextTool'], 'AnalysisInspect')
            self.assertEqual(details['candidateCount'], 1)
            self.assertTrue(details['candidatesComplete'])
            chosen = details['candidates'][0]['factRef']
            target, = formula_subjects(self.turn, [chosen])
            self.assertEqual(target['query']['dimensions'], {'MD_ORG': '07'})
        self.assertEqual(before, self.turn.state)

    async def test_retry_corrects_objective_fact_on_the_selected_source_without_retaining_failed_declaration(self):
        from analysis_extension.source_views import register
        capture, selection, _, receipt = self.source(False)
        source = register(self.turn, {**selection, 'columnNames': ['metric1'], 'rowIndices': [0]})
        source_ref = source['sourceRef']
        request = {'mode': 'ANALYSIS', 'goal': '解释所选数据的构成', 'subjectSources': [{'sourceRef': source_ref}]}
        await self.service.task(**request, materials=[{'role': 'PRIMARY', 'kinds': ['VALUES']}])
        runner = self.register_runner(capture, receipt)
        before = deepcopy(self.turn.state)
        objective = {'role': 'PRIMARY', 'capability': 'DATA_COMPOSITION', 'sourceRef': source_ref}

        with self.assertRaises(AnalysisError) as caught:
            await self.service.task(**request, objectives=[{**objective, 'question': '解释原选择的行',
                                                            'factRefs': ['fact_not_in_selection']}])
        self.assertEqual(caught.exception.code, 'PREPARATION_SUBJECT_NOT_UNIQUE')
        details = caught.exception.details
        self.assertEqual(details['sourceRef'], source_ref)
        self.assertEqual(details['invalidRefs'], ['fact_not_in_selection'])
        self.assertTrue(details['candidatesComplete'])
        candidate, = details['candidates']
        self.assertEqual(before, self.turn.state)
        runner.assert_not_awaited()

        corrected = await self.service.task(**request, objectives=[{**objective, 'question': '解释已核对的行',
                                                                    'factRefs': [candidate['factRef']]}])
        self.assertEqual(corrected['preparedFormulaInputs']['ready'], 1)
        formulas = [item for item in self.turn.state['objectives'] if item['capability'] == 'DATA_COMPOSITION']
        self.assertEqual([item['factRefs'] for item in formulas], [[candidate['factRef']]])
        self.assertEqual(self.turn.state['inputSetVersion'], before['inputSetVersion'])
        runner.assert_awaited_once()

    async def test_multiple_formula_sources_return_explicit_choices_without_adopting_on_failure(self):
        from analysis_extension.source_views import register
        _, selection, _, _ = self.source(False)
        sources = [register(self.turn, {**selection, 'columnNames': ['metric1'], 'rowIndices': [index]})
                   for index in (0, 1)]
        before = deepcopy(self.turn.state)
        with self.assertRaises(AnalysisError) as caught:
            await self.service.task(mode='ANALYSIS', goal='解释两组构成', materials=[{'role': 'PRIMARY', 'kinds': ['VALUES', 'FORMULAS']}],
                subjectSources=[{'sourceRef': source['sourceRef']} for source in sources],
                formulaSubjects=['展示名称'])
        self.assertEqual(caught.exception.code, 'FORMULA_SOURCE_REQUIRED')
        self.assertEqual({item['sourceRef'] for item in caught.exception.details['sources']},
                         {source['sourceRef'] for source in sources})
        self.assertEqual(caught.exception.details['nextTool'], 'AnalysisInspect')
        self.assertEqual(before, self.turn.state)

    def row_source(self, dimension, anchor, values, binding=None):
        raw, selection, _, receipt = batch_fixture(False)
        table = receipt['data']['stepResults'][0]['batchResults'][0]
        for metric, request_metric in zip(table['metrics'], table['request']['metrics']):
            metric['context']['effectiveDimensions'][dimension] = anchor
            if binding:
                metric['periodBinding'] = binding
                metric['selectedDimensions'][dimension] = anchor
                if binding == 'CELL':
                    metric['cellExp'] = metric['cellExp'].replace('-0N', 'DATATIME="' + anchor + '"')
                    request_metric['cellExp'] = metric['cellExp']
        table['columnRoles'][dimension] = {'kind': 'DIMENSION', 'dimCode': dimension, 'valueColumn': dimension}
        table['data']['columns'].append({'name': dimension, 'label': dimension, 'type': 'STRING'})
        for row, value in zip(table['data']['rows'], values):
            row[0] = '07'
            row.append(value)
        update(raw, receipt)
        ref = self.store.capture(OWNER, raw)
        self.turn.state.update(followupContext={'mode': 'CONTINUE'}, inheritedScope={'selections': [
            {**selection, 'captureRef': ref, 'columnNames': ['metric1'], 'grain': ['MD_ORG'], 'rowIndices': [1]}]})
        return self.store.get_capture(OWNER, ref), receipt

    async def test_unique_partial_subject_keeps_the_selected_project(self):
        from analysis_extension.budget_preparation import formula_subjects
        self.row_source('MD_PROJECT', 'P1', ['P1', 'P2'])
        target, = formula_subjects(self.turn, [{'MD_ORG': '07'}])
        self.assertEqual(target['query']['dimensions'], {'MD_ORG': '07', 'MD_PROJECT': 'P2'})
        self.assertEqual(target['subject'], {'MD_ORG': '07', 'MD_PROJECT': 'P2'})
        self.assertEqual(target['grain'], ['MD_ORG'])

    async def test_period_selected_from_row_drives_both_request_and_observation_match(self):
        from analysis_extension.budget_preparation import formula_subjects, form_selector
        capture, receipt = self.row_source('DATATIME', '2026N0001', ['2026N0001', '2025N0001'], 'EXECUTION')
        target, = formula_subjects(self.turn, [{'MD_ORG': '07'}])
        self.assertEqual(target['query']['periodCode'], '2025N0001')
        self.assertEqual(target['query']['targetDimensions']['DATATIME'], '2025N0001')
        self.assertNotIn('DATATIME', target['query']['dimensions'])
        runner = self.register_runner(capture, receipt)
        records = await self.service.budget_preparation.ensure(self.turn, [target], 'PRIMARY')
        selection = records[0]['selection']
        self.assertEqual(runner.await_count, 1)
        form = self.store.get_capture(OWNER, selection['captureRef'])
        from analysis_extension.adapters.budget_v2 import receipt_from_capture
        wrong = receipt_from_capture(form)
        form['request']['plan']['steps'][1]['formQuery']['periodCode'] = '2026N0001'
        other = wrong['data']['stepResults'][0]['formResults'][0]['runtime']['context']
        other['period'] = other['effectiveDimensions']['DATATIME'] = '2026N0001'
        update(form, wrong)
        self.assertIsNone(form_selector(form, wrong, target))

    async def test_fixed_cell_period_keeps_outer_version_and_unproven_offset_stops(self):
        from analysis_extension.budget_preparation import metric_target
        capture, receipt = self.row_source('DATATIME', '2026N0001', ['2026N0001', '2025N0001'], 'CELL')
        metric = receipt['data']['stepResults'][0]['batchResults'][0]['metrics'][0]
        target = metric_target(capture, receipt, metric, {'DATATIME': '2025N0001'})
        self.assertEqual(target['outer']['DATATIME'], '2026N0001')
        self.assertEqual(target['query']['targetDimensions']['DATATIME'], '2025N0001')
        self.assertIn('observationId', target['query'])
        for binding in ('OFFSET', None):
            with self.subTest(binding=binding), self.assertRaises(AnalysisError):
                metric_target(capture, receipt, {**metric, 'periodBinding': binding}, {'DATATIME': '2025N0001'})

    async def test_inferred_input_uses_inner_data_period_and_keeps_batch_grain(self):
        from analysis_extension.budget_preparation import formula_subjects
        from analysis_extension.prepared_inputs import infer_selections
        capture, receipt = self.row_source('DATATIME', '2026N0001', ['2026N0001', '2025N0001'], 'CELL')
        self.turn.state.update(materials=[{'role': 'PRIMARY', 'kinds': ['VALUES', 'FORMULAS']}])
        target, = formula_subjects(self.turn, [{'MD_ORG': '07'}])
        self.register_runner(capture, receipt)
        form_refs, _ = await self.service.budget_preparation._fetch(self.turn, [target])
        captures = {ref: self.store.get_capture(OWNER, ref) for ref in [capture['captureRef'], *form_refs]}
        scope = {'memberDimension': 'MD_ORG'}
        selectors = infer_selections(self.service, captures, scope)
        self.assertEqual(selectors[1]['grain'], ['MD_ORG'])
        # Business-query forms may already carry a source-confirmed grain. It
        # describes subjects, and must not change the observation identity.
        with patch('analysis_extension.prepared_inputs._confirmed_grain', return_value=['MD_ORG']):
            confirmed = infer_selections(self.service, captures, scope)
        self.assertEqual(confirmed, selectors)
        self.turn.state['inheritedScope']['selections'][0]['rowIndices'] = [0]
        with self.assertRaises(AnalysisError) as unselected:
            infer_selections(self.service, captures, scope)
        self.assertEqual(unselected.exception.code, 'PREPARATION_NEEDS_SELECTION')

    async def test_later_observation_supersedes_failed_subject_preparation(self):
        from analysis_extension.budget_preparation import formula_subjects
        capture, selection, scope, receipt = self.source(False)
        self.turn.state.update(materials=[{'role': 'PRIMARY', 'kinds': ['VALUES', 'FORMULAS']}], followupContext={'mode': 'CONTINUE'},
                               inheritedScope={'selections': [{**selection, 'columnNames': ['metric1']}]})
        targets = formula_subjects(self.turn, [{'MD_ORG': '07'}])
        self.turn.state['budgetFormulaTargets'] = targets
        runner = self.register_runner(capture, receipt)
        self.service.budget_preparation.runner = AsyncMock(return_value=([], {'code': 'SOURCE_UNAVAILABLE'}))
        failed = await self.service.budget_preparation.ensure(self.turn, targets, 'PRIMARY')
        self.assertEqual(failed[0]['error']['code'], 'SOURCE_UNAVAILABLE')
        self.service.budget_preparation.runner = runner
        refs, _ = await self.service.budget_preparation._fetch(self.turn, targets)
        inputs, selections, prep = await self.service.budget_preparation.for_build(
            [capture['captureRef'], *refs], [{**selection, 'columnNames': ['metric1']}], scope)
        self.assertEqual({key: prep[key] for key in ('expected', 'ready', 'issues')}, {'expected': 1, 'ready': 1, 'issues': []})
        self.assertEqual(len(selections), 2)
        self.assertEqual(runner.await_count, 1)

    async def test_explicit_and_automatic_subject_roots_merge_by_actual_observation(self):
        from analysis_extension.budget_preparation import formula_subjects
        capture, batch, scope, receipt = self.source(False)
        batch['columnNames'] = ['metric1']
        self.turn.state.update(materials=[{'role': 'PRIMARY', 'kinds': ['VALUES', 'FORMULAS']}], followupContext={'mode': 'CONTINUE'},
                               inheritedScope={'selections': [batch]})
        subjects = [{'MD_ORG': '07'}, {'MD_ORG': '05'}]
        targets = formula_subjects(self.turn, subjects)
        self.turn.state['budgetFormulaTargets'] = targets
        runner = self.register_runner(capture, receipt, amounts={'07': '85084700.00', '05': '1209100.00'})
        records = await self.service.budget_preparation.ensure(self.turn, targets, 'PRIMARY')
        reference = records[0]['selection']['captureRef']
        self.assertEqual(reference, records[1]['selection']['captureRef'])
        # 重现真实报文：省略唯一观察、重复写主体条件，并把固定科目写入了 grain。
        first = {'captureRef': reference, 'stepId': 'form1', 'preparedTargets': True,
                 'role': 'PRIMARY', 'targetDimensions': subjects[0], 'grain': ['MD_ORG', 'MD_BUDACCOUNT'],
                 'selectionReason': '用户指定对象'}
        second = {'captureRef': reference, 'stepId': 'form2', 'cellKeys': ['1:1'], 'role': 'PRIMARY'}
        refs = [capture['captureRef'], reference]
        inputs = [batch, first, {**first, 'observationId': 'input-form1'}, second]
        _, merged, summary = await self.service.budget_preparation.for_build(refs, inputs, scope)
        self.assertEqual(len(merged), 3)
        self.assertEqual(merged[1]['grain'], ['MD_ORG'])
        self.assertEqual(merged[1]['selectionReason'], first['selectionReason'])
        self.assertEqual([row['observationId'] for row in merged[1:]], ['input-form1', 'input-form2'])
        self.assertEqual({key: summary[key] for key in ('expected', 'ready', 'issues')}, {'expected': 2, 'ready': 2, 'issues': []})
        built = await self.service.build(refs, inputs, scope, [], 'equivalent-selector')
        self.assertEqual(built['factCount'], 4)
        artifact = self.store.get_analysis(OWNER, built['analysisRef'])
        batch_ids = [fact['factId'] for fact in artifact['facts'] if fact.get('batchId')]
        root_ids = {fact['factId'] for fact in artifact['facts'] if fact.get('cellKey')}
        work = [{'taskId': 'formula', 'kind': 'COMPUTATION', 'operator': 'FORMULA_CHECK', 'title': '主体公式构成',
                 'requiredEvidence': 'FORMULAS', 'targetRefs': batch_ids, 'refs': []}]
        request = dict(captureRefs=refs, selections=inputs, scope=scope, operations=[], requestKey='reuse-root-work', workPlan=work)
        result = await self.service.build(**request)
        stored = self.store.get_analysis(OWNER, result['analysisRef'])['plan']['workPlan'][0]
        self.assertEqual(set(stored['targetRefs']), root_ids)
        self.assertEqual(len(stored['refs']), 2)
        self.assertEqual(work[0]['targetRefs'], batch_ids)
        self.assertEqual(work[0]['refs'], [])
        self.assertEqual((await self.service.build(**request))['analysisRef'], result['analysisRef'])
        values_only = [{'taskId': 'values', 'kind': 'VALUES', 'title': '主体来源值', 'refs': batch_ids}]
        complete = await self.service.build(**{**request, 'requestKey': 'values-plus-required-formulas', 'workPlan': values_only})
        complete_plan = self.store.get_analysis(OWNER, complete['analysisRef'])['plan']['workPlan']
        self.assertEqual(complete_plan[0], values_only[0])
        self.assertEqual(len(complete_plan), 2)
        self.assertEqual(set(complete_plan[1]['targetRefs']), root_ids)
        self.assertEqual(len(complete_plan[1]['refs']), 2)
        from analysis_extension.budget_preparation import formula_fact_links
        mismatched = [{**fact, 'value': None} if fact.get('cellKey') else fact for fact in artifact['facts']]
        self.assertFalse(formula_fact_links(self.turn, mismatched, root_ids))
        from analysis_extension.prepared_inputs import bind_formula_work
        unverified = deepcopy(work)
        bind_formula_work(unverified, root_ids, artifact['derivedValues'], {})
        self.assertEqual(unverified, work)
        duplicate_check = {'derivedId': 'check1', 'operator': 'FORMULA_CHECK', 'inputRefs': ['root']}
        ambiguous_work = [{**work[0], 'targetRefs': ['root']}]
        bind_formula_work(ambiguous_work, {'root'}, [duplicate_check, {**duplicate_check, 'derivedId': 'check2'}], {})
        self.assertEqual(ambiguous_work[0]['refs'], [])
        self.assertEqual(runner.await_count, 1)

    async def test_distinct_roots_and_explicit_reference_are_not_merged(self):
        from analysis_extension.budget_preparation import _merge_prepared
        from analysis_extension.adapters.budget_v2 import receipt_from_capture
        capture, _, _, receipt = self.source()
        self.register_runner(capture, receipt)
        prepared = await self.service.budget_preparation.ensure(self.turn, batch_targets(self.service, capture), 'STRUCTURE')
        selected = prepared[0]['selection']
        source = self.store.get_capture(OWNER, selected['captureRef'])
        reply = receipt_from_capture(source)
        form = reply['data']['stepResults'][0]['formResults'][0]
        other = {**form['cells'][0], 'key': '2:1', 'row': 2}
        form['cells'].append(other)
        form['preparation'].update(targetCount=2, targetKeys=['1:1', '2:1'])
        update(source, reply)
        selectors = {key: selected[key] for key in ('captureRef', 'stepId', 'observationId')}
        addition = {**selectors, 'cellKeys': ['1:1'], 'includeFormulaDependencies': True, 'role': 'PRIMARY'}
        separate = {**selectors, 'cellKeys': ['2:1'], 'role': 'REFERENCE'}
        self.assertEqual(_merge_prepared([separate], addition, source), [separate, addition])
        # 即使样本的另一个格被误写成金额用途，也只能作为结构材料。
        sample = {**source, 'toolCallId': 'host-read-structure'}
        result = _merge_prepared([separate], {**addition, 'role': 'STRUCTURE'}, sample)
        self.assertEqual([item['role'] for item in result], ['STRUCTURE', 'STRUCTURE'])
        self.assertEqual(result[0]['cellKeys'], ['2:1'])
        with self.assertRaises(AnalysisError) as conflict:
            _merge_prepared([{**addition, 'role': 'REFERENCE'}], addition, source)
        self.assertEqual(conflict.exception.code, 'INPUT_ROLE_CONFLICT')
        wrong = {**selectors, 'preparedTargets': True, 'targetDimensions': {'MD_ORG': 'other'}}
        with self.assertRaises(AnalysisError) as missing:
            _merge_prepared([wrong], addition, source)
        self.assertEqual(missing.exception.code, 'PREPARED_TARGET_NOT_FOUND')
        # 同一步有两个观察时，省略观察的显式格不能靠取首项来去重。
        ambiguous = deepcopy(form)
        ambiguous['runtime']['observation']['observationId'] = 'another-observation'
        reply['data']['stepResults'][0]['formResults'].append(ambiguous)
        update(source, reply)
        unspecified = {key: value for key, value in separate.items() if key != 'observationId'}
        with self.assertRaises(AnalysisError) as error:
            _merge_prepared([unspecified], addition, source)
        self.assertEqual(error.exception.code, 'AMBIGUOUS_FORM')

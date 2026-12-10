import copy
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from analysis_extension.allocation_evidence import compare_allocation, declared_months, verify_allocation
from analysis_extension.budget_preparation import bind_objective_periods
from analysis_extension.budget_variance import variance_dataset, variance_selection
from analysis_extension.dimension_display import visible_headers
from analysis_extension.direct_query_delivery import unfinished_amount
from analysis_extension.document_data import formula_period_trend
from analysis_extension.models import AnalysisError
from analysis_extension.result_coverage import receipt_coverage


def observation(key, period, value, member='A', scene='BUDGET'):
    return {'ref': key, 'factId': key, 'bindingRef': 'template-in-task', 'sourceContextId': 'snapshot',
            'measureCode': 'amount', 'modelCode': 'form', 'unit': '元', 'scale': 1, 'sourceObjectId': 'org',
            'dimensions': {'DATATIME': period, 'MD_ITEM': member, 'MD_SCENE': scene, 'MD_ORG': 'org'},
            'dimensionNames': {'MD_SCENE': scene, 'MD_ITEM': member, 'MD_ORG': '单位'},
            'dataPeriod': period, 'valueState': 'PRESENT' if value is not None else 'NULL', 'value': value}


class PeriodDeliveryTest(unittest.TestCase):
    def test_verified_total_cannot_satisfy_an_explicit_list_of_quota_members(self):
        from analysis_extension.allocation_evidence import task_allocation_window, verified_plan
        question = '这两项分别是甲费用、乙费用。按2028年全年实际占比拆分。'
        window = task_allocation_window(question, '2028年全年', None, None)
        self.assertEqual(['甲费用', '乙费用'], window['requestedMembers'])
        proof = {'historyPeriod': window['quote'], 'method': 'HISTORY_SHARE', 'annualScopes': {'0': 'total'},
                 'memberNames': {'0': '费用合计'}, 'checkedHistoryShares': True, 'historyMonthCount': 12,
                 'historyBasis': {'0': 'ACTUAL_SHARES'}, 'historyPositions': 12, 'annualMembers': 1}
        artifact = {'derivedValues': [{'allocationEvidence': proof}]}
        self.assertFalse(verified_plan(artifact, window, ()))
        proof.update(annualScopes={'1':'a', '2':'b'}, memberNames={'1':'甲费用', '2':'乙费用'},
                     historyBasis={'1':'ACTUAL_SHARES','2':'ACTUAL_SHARES'}, historyPositions=24, annualMembers=2)
        self.assertTrue(verified_plan(artifact, window, ()))
        summary = task_allocation_window('按2028年全年实际占比拆分费用合计。', '2028年全年', None, None)
        self.assertNotIn('requestedMembers', summary)

    def test_monetary_quota_display_unit_preserves_source_value_and_scale(self):
        from analysis_extension.allocation_evidence import quota_unit
        row = observation('budget', '2030N0001', '120.55')
        row.update(unit=None, scale=None)
        row['dimensions']['MD_CURRENCY'] = 'CNY'
        self.assertEqual(quota_unit(row), '元')
        self.assertEqual(quota_unit({**row,'scale':'10000'}), '')
        self.assertEqual(quota_unit({**row,'unit':'万元'}), '万元')
        self.assertIsNone(row['unit'])
        self.assertEqual(row['value'], '120.55')

    def test_cohorts_from_separate_reads_of_one_snapshot_keep_their_own_populations(self):
        from analysis_extension.fact_closeout import _cohort_ranges
        from analysis_extension.model_closeout import artifact_closeout_records
        def fact(ref, role, org, value, source):
            row = observation(ref, '2030N0001', value)
            row['dimensions'].update(MD_ORG=org, MD_CURRENCY='CNY')
            row['dimensionNames']['MD_ITEM'] = '费用项目'
            return {**row, 'inputRole': role, 'sourceContextId': source}
        contexts = [{'sourceContextId': k, 'source': {'connectionFingerprint': 'provider'},
                     'dataContext': {'sourceId': 'src', 'snapshotId': 'snap', 'asOf': k}} for k in ('early','late')]
        artifact = {'facts': [fact('loss','PRIMARY','a','-3','early'), fact('a','REFERENCE','a','-3','late'),
                              fact('b','REFERENCE','b','9','late')], 'sourceContexts': contexts}
        facts, _ = artifact_closeout_records(artifact)
        result, = _cohort_ranges(facts)
        self.assertIn('主体 1 家', result)
        self.assertIn('对照 2 家', result)
        contexts[1]['dataContext']['snapshotId'] = 'other'
        facts, _ = artifact_closeout_records(artifact)
        self.assertFalse(_cohort_ranges(facts))

    def test_same_quota_returned_by_batch_and_form_is_used_once(self):
        from analysis_extension.monthly_plan import selected_quotas
        row = observation('batch', '2030N0001', '1200.00')
        row['dimensions']['MD_CURRENCY'] = 'CNY'
        row.update(batchId='batch1', sourceMeasureCode='money', modelCode=None,
                   context={'sourceId': 'source', 'snapshotId': 'snapshot', 'contextId': 'query'})
        cell = {**row, 'ref': 'cell', 'batchId': None, 'observationId': 'obs', 'cellKey': '1:1',
                'unit': None, 'scale': None, 'sourceMeasureCode': None, 'measureCode': 'money', 'modelCode': 'annual'}
        spec = {'memberDimension': 'MD_ITEM', 'members': ['A'], 'annualPeriod': '2030N0001', 'annualScenario': 'BUDGET'}
        _, bound = selected_quotas(spec, [row, cell])
        self.assertEqual('batch', bound['A']['ref'])
        for changed in ({'value': '1300'}, {'measureCode': 'volume'}, {'unit': '万元'}, {'valueState': 'NO_DATA'},
                        {'context': {**cell['context'], 'contextId': 'another'}}):
            with self.subTest(changed=changed), self.assertRaises(AnalysisError):
                selected_quotas(spec, [row, {**cell, **changed}])

    def test_member_specific_historical_instruction_can_coexist_with_fixed_rules(self):
        from analysis_extension.allocation_evidence import task_allocation_window
        fragment = '甲、乙分别按自己2026年前11个月的实际支出拆'
        text = '丙在6月和12月各确认一半。' + fragment + '，12月权重用各自前11个月的月均支出。'
        window = task_allocation_window(text, '2026年前11个月', None, None, fragment)
        self.assertEqual(11, len(window['periods']))
        self.assertNotEqual('HISTORY_SHARE', window.get('requiredMethod'))
        self.assertNotIn('requiredMethod', task_allocation_window(fragment, '2026年前11个月', None, None, fragment))
        intent = {'plans': [{'id': 'history', 'method': 'HISTORY_SHARE', 'userQuote': fragment}]}
        all_history = task_allocation_window(fragment, '2026年前11个月', None, None, fragment, intent)
        self.assertEqual('HISTORY_SHARE', all_history.get('requiredMethod'))

    def test_composition_binds_value_scenario_independently_of_display_and_anchor(self):
        from analysis_extension.source_views import bind_composition_scene, validate_current_amounts
        state = {'request': '两项费用的全年预计由哪些项目构成', 'queryIntent': {'scenario': '预计'},
                 'objectives': [{'capability': 'DATA_COMPOSITION', 'role': 'PRIMARY'}]}
        request = {'intentDraft': {'targets': [{'id': 'a'}, {'id': 'b'}], 'presentation': {'title': '全年预计'}}}
        bind_composition_scene(state, request)
        self.assertEqual([{'text': '预计', 'sourceText': '预计'}], request['intentDraft']['sharedConditions'])
        fact = {**observation('target', '2030N0001', '10'), 'formulaTarget': True}
        with self.assertRaises(AnalysisError) as raised:
            validate_current_amounts(state, {'facts': [fact]})
        self.assertEqual('COMPOSITION_SCENARIO_MISMATCH', raised.exception.code)
        requested = {**fact, 'dimensions': {**fact['dimensions'], 'MD_SCENE': 'FORECAST'},
                     'dimensionNames': {}, 'valueState': 'NO_DATA', 'value': None,
                     'scenarioFallback': {'fromValue': 'BUDGET', 'toValue': 'FORECAST'}}
        validate_current_amounts(state, {'facts': [requested, {**fact, 'formulaTarget': False}]})
        distinct = {'intentDraft': {'targets': [{'id': 'a'}, {'id': 'b'}]}}
        bind_composition_scene({**state, 'request': '分别查预算和实际的构成'}, distinct)
        self.assertNotIn('sharedConditions', distinct['intentDraft'])

    def test_automatic_formula_targets_follow_the_requested_actual_months(self):
        from analysis_extension.prepared_inputs import plan_formula_targets
        facts = [observation('nov', '2030Y0011', '12', scene='ACTUAL'),
                 observation('dec', '2030Y0012', None, scene='ACTUAL'),
                 observation('quota', '2031N0001', '130')]
        roots = {f['factId'] for f in facts}
        state = {'allocationHistory': {'periods': [f'2030Y{n:04d}' for n in range(1, 12)]}}
        self.assertEqual({'nov', 'quota'}, plan_formula_targets(state, roots, facts))
        state['allocationHistory']['periods'].append('2030Y0012')
        self.assertEqual(roots, plan_formula_targets(state, roots, facts))
        state['objectives'] = [{'capability': 'DATA_COMPOSITION'}]
        state['allocationHistory']['periods'].pop()
        self.assertEqual(roots, plan_formula_targets(state, roots, facts))

    def test_source_attainment_and_explanatory_reconstruction_have_distinct_roles(self):
        from analysis_extension.budget_variance import attainment_basis, check_attainment_conclusion
        facts = [dict(observation('b', '2030N0001', '100'), formulaTarget=True, headers=['甲指标']),
                 dict(observation('a', '2030N0001', '85', scene='ACTUAL'), formulaTarget=True, headers=['甲指标'])]
        q = '甲指标的预算完成情况'
        basis = attainment_basis({'facts': facts}, q)
        self.assertEqual('85.00', basis[0]['completionPercent'])
        with self.assertRaises(AnalysisError) as error:
            check_attainment_conclusion(basis, q, '甲指标是否完成预算取决于预算数如何确认。')
        self.assertEqual('ATTAINMENT_BASIS_CONFLICT', error.exception.code)
        check_attainment_conclusion(basis, q, '甲指标按表列预算完成85%，按明细测算的结果仅供核对差异。')
        check_attainment_conclusion(basis, '分别按两种基准分析甲指标的预算完成情况', '甲指标是否完成预算取决于所选基准。')

    def test_partial_monthly_report_distinguishes_suggested_amounts_from_history(self):
        from analysis_extension.allocation_display import shows_monthly_proposal
        table = '<table><tr><th>项目</th><th>1月（元）</th></tr><tr><td>费用甲</td><td>99</td></tr></table>'
        self.assertTrue(shows_monthly_proposal({}, '<h2>分月预算建议</h2>' + table))
        self.assertFalse(shows_monthly_proposal({}, '<h2>逐月实际</h2>' + table))
        self.assertFalse(shows_monthly_proposal({}, '<p>年度额度仍待取得，暂列已取得的历史支出。</p>'))

    def test_new_period_and_scene_keep_the_inherited_entity_and_other_coordinates(self):
        from analysis_extension.followup_scope import _row_keys
        names = ['MD_ORG', 'MD_GLFY', 'MD_CURRENCY', 'DATATIME', 'MD_SCENE']
        table = {'columnRoles': {n: {'kind': 'DIMENSION', 'dimCode': n} for n in names},
                 'data': {'columns': [{'name': n} for n in names],
                          'rows': [['org', 'cost', 'CNY', '2031N0001', 'BUDGET']]}}
        from analysis_extension.models import digest
        for changed, keep in [({'period', 'scenario'}, names[:3]), ({'period'}, [*names[:3], 'MD_SCENE']),
                              ({'scenario'}, names[:4]), (set(), names)]:
            with self.subTest(changed=changed):
                fields, allowed = _row_keys(table, None, changed)
                self.assertEqual(fields, keep)
                self.assertNotIn(digest(['different-org', *table['data']['rows'][0][1:len(keep)]]), allowed)

    def test_native_selected_facts_control_form_roots_by_business_series(self):
        from analysis_extension.prepared_inputs import _returned_roots
        year = '2031N0001'
        quarters = [f'2031J{i:04}' for i in range(1, 5)]
        months = [f'2031Y{i:04}' for i in range(1, 13)]
        context = {'target': {'formBindingKey': 'expenses'}, 'period': year}
        cells = [dict(observation(period, period, '1'), key=period) for period in [year, *quarters, *months]]
        cells.append(dict(observation('other', months[0], '2', member='B'), key='other'))
        form = {'preparation': {'targetKeys': [cell['key'] for cell in cells]}}
        scopes = [(year, [year]), (year, quarters), (year, months), (months[0], [months[0]])]
        for requested, selected in scopes:
            with self.subTest(requested=requested, selected=selected):
                rows = [observation(code, code, None if code == months[-1] else '1') for code in selected]
                proof = {'groups': [{'selectedFactIds': selected, 'selectedPeriods': selected, 'requestedPeriod': requested}]}
                receipt = {'data': {'resultSets': [{'context': {**context, 'dataPeriodSelection': proof}, 'rows': rows}]}}
                with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', return_value=receipt), \
                        patch('analysis_extension.grid_files.captured_cells', return_value=cells):
                    self.assertEqual(_returned_roots({'originalToolName': 'execute_budget_query'}, form, context),
                                     [*selected, 'other'])

    def test_monthly_values_work_distinguishes_successful_empty_from_failed_reads(self):
        from analysis_extension.completion import completion_summary
        fact = observation('month', '2026Y0012', None)
        work = {'taskId': 'months', 'kind': 'VALUES', 'title': '十二月实际', 'refs': ['month']}
        artifact = {'plan': {'workPlan': [work]}, 'facts': [fact], 'relations': [], 'derivedValues': []}
        for state, expected in [('NULL', 'READY'), ('NO_DATA', 'READY'), ('FAILED', 'INCOMPLETE')]:
            with self.subTest(state=state):
                fact['valueState'] = state
                self.assertEqual(completion_summary(artifact)['state'], expected)

    def test_changed_followup_keeps_business_anchors_and_demands_matching_facts(self):
        from analysis_extension.source_views import reconcile_history_inputs, validate_current_amounts
        from analysis_extension.conversation_context import evidence_turn
        src = {'role': 'PRIMARY', 'sourceRef': 'annual', 'inputRef': 'a',
               'selection': {'captureRef': 'old', 'resultSetId': 'id'}}
        native = observation('f', '2031N0001', '50', scene='FORECAST')
        native['dimensionNames']['MD_SCENE'] = '预计数'
        receipt = {'data': {'resultSets': [{'resultSetId': 'id', 'context': {'period': '2032N0001'}, 'rows': [native]}]}}
        for period, scene, reuse in [('2031年全年', '预计', True), ('2032年', '预计', False),
                                    ('2031年', '实际', False)]:
            with self.subTest(period=period, scene=scene):
                state = {'turnKey': 'new', 'selectedContextRefs': ['ctx'], 'businessContexts': [
                    {'contextRef': 'ctx', 'adoptedInputs': [src]}], 'queryIntent': {'period': period, 'scenario': scene},
                    'followupContext': {'mode': 'CONTINUE', 'changedFields': ['period', 'scenario']},
                    'inheritedScope': {'selections': [src['selection']]}, 'adoptedInputs': [src], 'formulaBase': {'key': 'old'}}
                turn = SimpleNamespace(state=state, service=SimpleNamespace(owner='test', store=Mock()))
                turn.service.store.get_capture.return_value = {'originalToolName': 'execute_budget_query'}
                with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', return_value=receipt):
                    info = reconcile_history_inputs(turn)
                self.assertEqual(bool(state['adoptedInputs']), reuse)
                self.assertEqual(state['inheritedScope']['selections'], [src['selection']])
                if not reuse:
                    self.assertEqual(info['nextTool'], 'execute_budget_query')
                    self.assertNotIn('formulaBase', state)
                    self.assertIs(evidence_turn(turn), turn)
                    with self.assertRaises(AnalysisError):
                        validate_current_amounts(state, {'facts': [{'captureRefs': ['old']}]})
                    validate_current_amounts(state, {'facts': [{'captureRefs': ['new']}]})

    def test_annual_formula_uses_original_months_even_when_values_are_equal(self):
        parent = observation('total', '2028N0001', '48')
        rows = [observation(f'f{n}', f'2028Y{n:04}', '4') for n in range(1, 13)]
        node = {'factRef': 'total', 'shortLabel': '费用', 'unit': '元', 'constant': {'value': '0'},
                'contributions': [{'coefficient': '1'} for _ in rows]}
        graph = formula_period_trend(node, parent, rows[::-1])
        self.assertEqual([f'2028Y{n:04}' for n in range(1, 13)], [p['code'] for p in graph['periods']])
        self.assertEqual([('4', 0.5)] * 12, [(p['value'], p['height']) for p in graph['series'][0]['points']])
        rows[1]['valueState'] = 'NULL'
        self.assertIsNone(formula_period_trend(node, parent, rows)['series'][0]['points'][1]['value'])
        for change in ('member', 'duplicate', 'subtract', 'different unit', 'hidden time'):
            with self.subTest(change=change):
                data, config = copy.deepcopy(rows), copy.deepcopy(node)
                if change == 'member':
                    data[1]['dimensions']['MD_ITEM'] = 'B'
                elif change == 'duplicate':
                    data[1] = data[0]
                elif change == 'subtract':
                    config['contributions'][1]['coefficient'] = '-1'
                elif change == 'different unit':
                    data[0]['unit'] = '吨'
                else:
                    data[0]['formContext'] = {'hiddenDimensionCodes': ['DATATIME']}
                self.assertIsNone(formula_period_trend(config, parent, data))

    def test_hidden_labels_do_not_remove_a_visible_dimension_with_the_same_member(self):
        fact = observation('a', '2026Y0001', '10')
        fact.update(headers=['费用', '一部', '2026年1月'], formContext={'hiddenDimensionCodes': ['MD_HIDDEN']})
        fact['dimensions']['MD_HIDDEN'] = '01'
        fact['dimensionNames']['MD_HIDDEN'] = '一部'
        self.assertEqual(['费用', '2026年1月'], visible_headers(fact))
        fact['dimensions']['MD_VISIBLE'] = '01'
        fact['dimensionNames']['MD_VISIBLE'] = '一部'
        self.assertEqual(fact['headers'], visible_headers(fact))

    def test_history_summary_uses_covered_months_and_keeps_scenarios_separate(self):
        rows = [observation('b', '2026Y0001', '7'), observation('a','2026Y0003', None, scene='ACTUAL')]
        for row in rows:
            row['title'] = '费用_密级'
            row['dimensionNames']['MD_CONF'] = '密级'
        receipt = {'status': 'SUCCEEDED', 'data': {'resultSets': [{'context': {'formName':'原表',
                   'hiddenDimensionCodes':['MD_CONF']}, 'rows': rows}]}}
        lines = receipt_coverage(receipt)
        self.assertEqual(2, len(lines))
        self.assertIn('1条，其中0条有值', lines[1])
        self.assertIn('2026年3月', lines[1])
        self.assertNotIn('2026年2月', str(lines))
        self.assertNotIn('密级', str(lines))
        self.assertNotIn('配对', str(lines))

    def test_source_only_delivery_honours_design_from_both_receipt_and_artifact(self):
        from analysis_extension.fact_closeout import summarize
        from analysis_extension.model_closeout import artifact_closeout_records
        from analysis_extension.review_materials import business_query_projection
        hidden = ['MD_INTERNAL']
        ctx = {'formName': '费用原表', 'hiddenDimensionCodes': hidden}
        facts = [observation(str(i), '2026Y0002', '15') for i in (1, 2)]
        for i, row in enumerate(facts):
            row['dimensions']['MD_INTERNAL'] = str(i)
            row['dimensionNames']['MD_INTERNAL'] = '内部成员' + str(i)
            row.update(headers=['费用', row['dimensionNames']['MD_INTERNAL'], '{-0N,2Y}'],
                       title='费用_' + row['dimensionNames']['MD_INTERNAL'],
                       expression='MODEL[AMOUNT,-0N,2Y,MD_INTERNAL]', formContext=ctx)
        frozen = copy.deepcopy(facts)
        archived, _ = artifact_closeout_records({'facts': facts})
        source = {'data': {'resultSets': [{'context': ctx, 'rows': facts}]}}
        with patch('analysis_extension.review_materials.business_table_view', return_value={}):
            contexts, query_rows, _ = business_query_projection({'captureRef': 'saved'}, source, {})
        for material in ({'facts': archived}, {'contexts': [contexts], 'facts': query_rows}):
            result = summarize(material, 'REVIEW_LIMIT')
            self.assertEqual(2, result['evidenceSummary']['displayedFactCount'])
            self.assertEqual(['1', '2'], result['usedRefs'])
            self.assertIn('2026年2月', result['answer'])
            self.assertIn('费用', result['answer'])
            for label in ('内部成员', 'MD_INTERNAL', '{-0N,2Y}'):
                self.assertNotIn(label, result['answer'])
        self.assertEqual(frozen, facts)

    def test_model_discovery_and_python_sample_use_visible_coordinates_but_execution_keeps_them(self):
        from analysis_extension.dimension_display import inspect_record
        from analysis_extension.input_contract import field_catalog, public_input
        item = observation('source', '2030Y0003', '12')
        item['formContext'] = {'hiddenDimensionCodes': ['MD_ITEM'], 'effectiveDimensions': {'MD_ITEM': 'A'}}
        item['dimensionNames']['MD_ITEM'] = '内部名称'
        item.update(headers=['费用', '内部名称'], title='费用_内部名称', resolvedDimensions=dict(item['dimensions']))
        for view in (inspect_record(item), field_catalog([item])['examples'][0]):
            self.assertNotIn('MD_ITEM', str(view))
            self.assertNotIn('内部名称', str(view))
            self.assertEqual(view['ref'], 'source')
            self.assertEqual(view['dimensions']['DATATIME'], '2030Y0003')
        self.assertEqual(public_input(item)['dimensions']['MD_ITEM'], 'A')
        self.assertEqual(item['formContext']['effectiveDimensions'], {'MD_ITEM': 'A'})

    def test_source_only_and_business_review_do_not_disclose_a_hidden_data_period(self):
        from analysis_extension.fact_closeout import summarize
        from analysis_extension.review_business_markdown import render_business_markdown
        fact = observation('f', '2030Y0003', '12')
        fact.update(objectLabel='内部机构', headers=['金额', '2030年3月', '内部机构'],
                    grain=['MD_ORG'], formContext={'hiddenDimensionCodes':['DATATIME','MD_ORG']})
        fact['dimensionNames']['MD_ORG'] = '内部机构'
        fact['dimensionNames']['DATATIME'] = '2030年3月'
        answer = summarize({'facts':[fact]}, 'REVIEW_LIMIT')['answer']
        self.assertNotIn('数据时期', answer)
        self.assertNotIn('对象', answer)
        review = render_business_markdown({'facts':[fact]}, {})
        for text in (answer, review):
            self.assertIn('金额', text)
            self.assertNotIn('内部机构', text)
            self.assertNotIn('2030年3月', text)

    def test_new_reference_lookup_can_use_its_own_date_before_any_receipt_exists(self):
        from analysis_extension.budget_period_selection import bind_value_period
        service = Mock()
        request = {'intentDraft': {'targets': [{'id': 'target', 'periodText': '2031年第2季度'}]}}
        goal = {'role': 'REFERENCE', 'capability': 'VALUES', 'dataPeriod': '2031年第2季度'}
        bound = bind_objective_periods(service, [goal])[0]
        self.assertEqual(bound['dataPeriod'], '2031J0002')
        service.store.get_source_view.assert_not_called()
        bind_value_period(request, bound['dataPeriod'])
        self.assertEqual(request['scope'], {'periodRequest': {'kind': 'PERIOD',
                         'start': {'type': 'QUARTER', 'year': 2031, 'period': 2}}})
        bind_value_period(request, bound['dataPeriod'])
        for conflict in ({'scope': {'periodCode': '2030J0002'}},
                         {'scope': {'periodRequest': {'kind': 'YEAR_TO_DATE', 'end': {'type': 'QUARTER', 'year': 2031, 'period': 2}}}},
                         {'intentDraft': {'targets': [{'periodText': '2031年3月'}]}}):
            with self.subTest(conflict=conflict), self.assertRaisesRegex(AnalysisError, '时期'):
                bind_value_period(conflict, bound['dataPeriod'])

    def test_composition_from_selected_members_uses_their_observed_date(self):
        from analysis_extension.objectives import resolve_dependencies
        service = SimpleNamespace(store=Mock(), owner='owner')
        service.store.get_source_view.return_value = {'selection': {'captureRef': 'c', 'resultSetId': 's'}}
        one = observation('first', '2030Y0001', '10')
        two = observation('second', '2030Y0002', None)
        data = {'data': {'resultSets': [{'resultSetId': 's', 'rows': [one, two]}]}}
        goal = {'capability': 'DATA_COMPOSITION', 'role': 'PRIMARY', 'membersFromObjective': 'group',
                'dataPeriod': '2030年2月'}
        values = {'capability': 'VALUES', 'role': 'REFERENCE', 'dataPeriod': '2030年2月', 'sourceRef': 's'}
        selection = {'sourceRef': 's', 'rowCount': 2}
        with patch('analysis_extension.budget_preparation.receipt_from_capture', return_value=data), \
                patch('analysis_extension.objectives.dependency_sources', return_value=[selection]):
            dependent = bind_objective_periods(service, [goal])[0]
            resolve_dependencies(SimpleNamespace(service=service, state={'objectives': [dependent]}))
            self.assertEqual((dependent['sourceRef'], dependent['factRefs']), ('s', ['second']))
            with self.assertRaises(AnalysisError):
                bind_objective_periods(service, [values])
            data['data']['resultSets'][0]['rows'] = [two]
            self.assertEqual(bind_objective_periods(service, [values])[0]['dataPeriod'], '2030Y0002')
            selection['rowCount'] = 0
            resolve_dependencies(SimpleNamespace(service=service, state={'objectives': [dependent]}))
            self.assertNotIn('factRefs', dependent)

    def test_drill_selects_only_the_given_period_in_each_frozen_source(self):
        service = SimpleNamespace(store=Mock(), owner='owner')
        service.store.get_source_view.side_effect = lambda _, ref: {'selection': {'captureRef':'cap','resultSetId':ref}}
        data = {'data': {'resultSets': [{'resultSetId': scene, 'rows':[observation(scene+str(month),
                f'2026Y{month:04}', '12', scene=scene) for month in (1, 2)]} for scene in ('BUDGET', 'ACTUAL')]}}
        objs = [{'capability':'DATA_COMPOSITION','sourceRef':s,'dataPeriod':'2026年2月'} for s in ('BUDGET','ACTUAL')]
        with patch('analysis_extension.budget_preparation.receipt_from_capture', return_value=data):
            selected = bind_objective_periods(service, objs)
            self.assertEqual([['BUDGET2'], ['ACTUAL2']], [r['factRefs'] for r in selected])
            with self.assertRaises(AnalysisError):
                bind_objective_periods(service, [dict(objs[0], factRefs=['ACTUAL2'])])
            with self.assertRaises(AnalysisError):
                bind_objective_periods(service, [dict(objs[0], dataPeriod='2026年3月')])

    def test_monthly_description_keeps_source_column_and_all_non_time_coordinates(self):
        from analysis_extension.native_analysis import describe
        rows = []
        for i, amount in enumerate(('12', None, '18'), 1):
            date = f'2031Y{i:04}'
            row = observation('row' + str(i), date, amount)
            rows.append(dict(row, objectId=date, period=date, grain=['DATATIME'],
                             captureRef='capture', stepId='step', batchId='batch', columnName='amount'))
        result = describe(rows, {'memberDimension': 'DATATIME'}, {})
        self.assertEqual(2, result['counts']['observed'])
        self.assertEqual(1, result['counts']['unavailable'])
        self.assertEqual('30', result['value'])
        for changed in ({'columnName': 'other'}, {'dimensions': dict(rows[0]['dimensions'], MD_SCENE='ACTUAL')},
                        {'captureRef': 'other'}):
            with self.subTest(changed=changed), self.assertRaises(AnalysisError) as error:
                describe([dict(rows[0], **changed), *rows[1:]], {'memberDimension': 'DATATIME'}, {})
            self.assertEqual('METRIC_CONFLICT', error.exception.code)

    def test_period_drill_accepts_analysis_fact_id_only_for_its_own_receipt_cell(self):
        service = SimpleNamespace(store=Mock(), owner='owner', sources=Mock())
        service.store.get_source_view.return_value = {'selection': {'stepId': 's', 'batchId': 'b',
                'captureRef': 'capture', 'columnNames': ['amount']}}
        dates = ['2031Y0001', '2031Y0002']
        origins = [dict(stepId='s', batchId='b', rowIndex=i, sourceColumn='amount', originId='orig'+str(i))
                   for i in range(2)]
        service.sources.catalog.return_value = [dict(stepId='s', batchId='b', rowIndex=i, columnName='amount',
                                                    factId='analysis'+str(i)) for i in range(2)]
        receipt = {'data': {'origins': origins, 'resultSets': [{'resultSetId': 'rs', 'rows': [
            dict(dataPeriod=day, factId='native'+str(i), originRefs=['orig'+str(i)]) for i, day in enumerate(dates)]}]}}
        item = {'sourceRef': 'source', 'capability': 'DATA_COMPOSITION', 'dataPeriod': dates[1], 'factRefs': ['analysis1']}
        with patch('analysis_extension.budget_preparation.receipt_from_capture', return_value=receipt):
            self.assertEqual(['native1'], bind_objective_periods(service, [item])[0]['factRefs'])
            for wrong in ('analysis0','other','native0'):
                with self.subTest(wrong=wrong), self.assertRaises(AnalysisError) as error:
                    bind_objective_periods(service, [dict(item, factRefs=[wrong])])
                self.assertEqual(['native1'], error.exception.details['eligibleFactRefs'])
            service.store.get_source_view.return_value = {'selection': {'captureRef': 'capture', 'resultSetId': 'rs'}}
            self.assertEqual(['native1'], bind_objective_periods(service, [item])[0]['factRefs'])

    def test_variance_ties_and_missing_observations(self):
        facts = [observation(f'{s}{i}', f'2026Y{i:04}', str(value), scene=s)
                 for s, amounts in [('BUDGET',[2, 2, 5, 8]), ('ACTUAL',[4, 4, 3])] for i, value in enumerate(amounts, 1)]
        def select():
            return variance_selection({}, {f['factId']: f for f in facts}, {})
        data, _ = variance_dataset(select())
        self.assertEqual(2, len(data['maximumDifference']['members']))
        self.assertTrue(data['maximumDifference']['positive'])
        self.assertEqual(1, data['missingCount'])
        for f in facts:
            if f['dimensions']['MD_SCENE'] == 'ACTUAL':
                f['value'] = '1'
        self.assertFalse(variance_dataset(select())[0]['maximumDifference']['positive'])
        facts.append(dict(facts[0], factId='duplicate'))
        self.assertIsNone(select())

    def test_brief_uses_source_to_identify_a_terminal_unfinished_amount(self):
        self.assertTrue(unfinished_amount('金额达到 12,345.', '12,345.67 元'))
        self.assertFalse(unfinished_amount('金额达到 12,345.67。', '12,345.67 元'))
        self.assertFalse(unfinished_amount('金额达到 123.', '另一个值为 1123.90'))
        for text in ('各期发生额为 1.00—', '区间为 1.00 至'):
            self.assertTrue(unfinished_amount(text, '1.00—2.00 元'))
        self.assertFalse(unfinished_amount('区间为 1.00—2.00 元。', '1.00—2.00 元'))


class MonthlyAllocationTest(unittest.TestCase):
    def setUp(self):
        self.months = [f'2034Y{n:04}' for n in range(1, 13)]
        self.window = declared_months('2030年前11个月', '参考 2030 年前 11 个月的实际情况')
        self.facts = [observation('quota','2034N0001','120')]
        self.facts += [observation('old'+p,p,'10',scene='ACTUAL') for p in self.window['periods']]
        self.table = {'derivedId':'derived_run_plan','pythonRunRef':'run','outputKind':'TABLE',
                      'rows':[{'period':p, 'member':'A','amount':'10'} for p in self.months],
                      'columns':[{'name':k} for k in ('period','member','amount')],
                      'inputRefs':[f['ref'] for f in self.facts]}
        self.basis = {'method':'GUIDED','memberDimension':'MD_ITEM','historyScenario':'ACTUAL','annualRefs':['quota'],'output':'plan',
                      'columns':{k:k for k in ('period','member','amount')}}

    def verify(self):
        return verify_allocation(self.basis, self.window, self.facts, [self.table])

    def test_coverage_comes_from_declared_window_and_used_inputs(self):
        self.facts[-1].update(value=None, valueState='NULL')
        self.facts[-2]['value'] = '0'
        self.assertEqual(11, self.verify()['historyPositions'])
        self.table['inputRefs'].remove(self.facts[-1]['ref'])
        with self.assertRaisesRegex(AnalysisError,'2030Y0011'):
            self.verify()
        with self.assertRaises(AnalysisError):
            declared_months('2030年','2030年前11个月')
        self.assertEqual(12, len(declared_months('2030年全年','2030 年全年的实际')['periods']))

    def test_history_scenario_uses_names_from_selected_source_and_reports_ambiguity(self):
        self.basis['historyScenario'] = '已执行'
        for row in self.facts[1:]:
            row['dimensionNames']['MD_SCENE'] = '已执行'
        other = copy.deepcopy(self.facts[-1])
        other.update(ref='other', bindingRef='other-table')
        other['dimensions']['MD_SCENE'] = 'ACTUAL_ALT'
        self.facts.append(other)
        self.assertEqual(11, self.verify()['historyPositions'])
        other['bindingRef'] = self.facts[0]['bindingRef']
        with self.assertRaises(AnalysisError) as raised:
            self.verify()
        self.assertEqual('AMBIGUOUS_TABLE_MEMBER', raised.exception.code)
        self.basis['historyScenario'] = 'ACTUAL'
        self.assertEqual(11, self.verify()['historyPositions'])
        self.basis['historyScenario'] = '未确认情景'
        with self.assertRaises(AnalysisError) as raised:
            self.verify()
        self.assertEqual('UNKNOWN_FILTER_MEMBER', raised.exception.code)

    def test_history_scenario_must_be_unambiguous_across_plan_members(self):
        self.basis['historyScenario'] = '执行数'
        self.basis['annualRefs'].append('quotaB')
        for row in list(self.facts):
            is_quota = row['ref'] == 'quota'
            if not is_quota:
                row['dimensionNames']['MD_SCENE'] = '执行数'
            second = observation(row['ref']+'B', row['dimensions']['DATATIME'], row['value'],
                                 member='B', scene='BUDGET' if is_quota else 'ACTUAL_ALT')
            if not is_quota:
                second['dimensionNames']['MD_SCENE'] = '执行数'
            self.facts.append(second)
            self.table['inputRefs'].append(second['ref'])
        self.table['rows'].extend(dict(r, member='B') for r in list(self.table['rows']))
        with self.assertRaises(AnalysisError) as raised:
            self.verify()
        self.assertEqual('AMBIGUOUS_TABLE_MEMBER', raised.exception.code)

    def test_report_revision_keeps_both_published_monthly_plans_and_their_own_windows(self):
        from analysis_extension.allocation_evidence import delivered_plan_comparison, verified_plan
        baseline = {'analysisRef':'ana_100:3', 'outputRef':'historical'}
        proof = dict(self.verify(), method='GUIDED', comparison={**baseline, 'previousAmounts': {'A':{p:'10' for p in self.months}}})
        table = dict(self.table, allocationEvidence=proof)
        store = Mock()
        store.get_analysis.return_value = {'publicationState':'PUBLISHED', 'derivedValues':[table]}
        state = {'businessContexts':[{'contextRef':'first', 'analysisRef':'ana_200:2', 'status':'PARTIAL'}]}
        service = SimpleNamespace(turn=SimpleNamespace(state=state), owner='owner', store=store)
        request = '沿用已算好的两版月表，核对本版和按2025年实际编制的历史版之间的差额。'
        saved = delivered_plan_comparison(service, request, None)
        self.assertEqual({'analysisRef':'ana_200:2', 'outputRef':table['derivedId'],
                          'historyPeriod': self.window['quote'], 'baseline': baseline,
                          'historyWindow': {'quote': self.window['quote'], 'periods': self.window['periods'],
                                            'periodScenarios': {p: 'ACTUAL' for p in self.window['periods']}}}, saved)
        window = dict(self.window, deliveredOutputRef=saved['outputRef'])
        self.assertTrue(verified_plan({'derivedValues':[table]}, window, [baseline]))
        self.assertFalse(verified_plan({'derivedValues':[dict(table, derivedId='different')]}, window, [baseline]))
        self.assertIsNone(delivered_plan_comparison(service, request+'请改按今年实际重新拆分。', None))
        self.assertIsNone(delivered_plan_comparison(service, request, {'mode':'NEW'}))
        store.get_analysis.return_value['publicationState'] = 'DRAFT'
        self.assertIsNone(delivered_plan_comparison(service, request, None))

    def test_wide_and_long_plans_compare_the_same_member_periods(self):
        original = copy.deepcopy(self.table)
        original['allocationEvidence'] = self.verify()
        self.basis['columns'] = {'period':'period','memberColumns':{'A':'c1'}}
        self.table['columns'] = [{'name':'period'},{'name':'c1'}]
        self.table['rows'] = [{'period':p,'c1':str(v)} for p,v in zip(self.months,[5,15]+[10]*10)]
        proof = self.verify()
        prior = {'analysisRef':'prior:1','derivedValues':[original]}
        delta = compare_allocation(proof,self.table,prior,original['derivedId'])
        self.assertEqual(12, delta['positions'])
        self.assertEqual({'-5','5'}, {row['difference'] for row in delta['largestChanges']})
        from analysis_extension.allocation_evidence import allocation_review_evidence
        from analysis_extension.review_request import make_review_request
        from analysis_extension.service import compact_derived
        self.table['allocationEvidence'] = {**proof, 'comparison':delta}
        evidence = allocation_review_evidence(self.table)
        shown = compact_derived([self.table])[0]['allocationEvidence']['comparison']
        self.assertEqual(evidence['comparison'], shown)
        self.assertEqual(self.months[:2], shown['largestMonthlyChanges'])
        self.assertEqual({'period':self.months[0], 'previous':'10', 'current':'5', 'difference':'-5',
                          'memberDifferences':['-5']}, shown['monthlyChanges'][0])
        for stage in ('CALCULATION', 'FINAL_BUSINESS'):
            wire = make_review_request({'reviewStage':stage, 'derived':[{'derivedId':self.table['derivedId'],
                'allocationEvidence':evidence}]}).markdown
            self.assertIn('本版合计', wire)
            self.assertIn('-5', wire)
        self.assertIn('previousAmounts', delta)
        original.pop('allocationEvidence')
        with self.assertRaises(AnalysisError):
            compare_allocation(proof,self.table,prior,original['derivedId'])

    def test_report_uses_its_chosen_monthly_plan_after_recalculation(self):
        from analysis_extension.allocation_evidence import report_plan_refs, report_values
        def output(ref, method='GUIDED', scope='unit-a', history='2030年实际'):
            return {'derivedId':ref, 'allocationEvidence':{'columns':{'period':'month'}, 'annualScopes':{'A':scope},
                    'method':method, 'requestedMethod':method, 'historyPeriod':history}}

        products = [output('trial'), output('selected'), output('retry'), output('baseline', method='HISTORY_SHARE'),
                    output('other-unit', scope='unit-b'), output('different-year', history='2029年实际'),
                    {'derivedId':'monthly-variance'}]
        artifact = {'derivedValues':products}
        selected = report_plan_refs(artifact, ['charts/selected.svg'])
        self.assertEqual(selected, ['selected','baseline','other-unit','different-year'])
        self.assertEqual(report_plan_refs(artifact, []), ['retry','baseline','other-unit','different-year'])
        self.assertEqual(report_plan_refs(artifact, ['trial','charts/retry.svg'])[:2], ['trial','retry'])
        published = {**artifact, 'freeDocument':{'allocationOutputRefs':selected}}
        self.assertEqual([v['derivedId'] for v in report_values(published)], [*selected,'monthly-variance'])
        self.assertEqual(report_values(artifact),products)
        self.assertEqual(len(published['derivedValues']),7)

    def test_authored_inline_month_tables_keep_their_distinct_choices(self):
        from analysis_extension.allocation_evidence import report_plan_refs
        proof = {**self.verify(), 'method':'GUIDED','memberNames':{'A':'服务费'}}
        first = {**self.table,'derivedId':'first','allocationEvidence':proof}
        second = {**first,'derivedId':'second','rows':[dict(r,amount=str(n)) for r,n in
                    zip(first['rows'], [5,15]+[10]*10)]}
        artifact = {'derivedValues':[first,second], 'facts':self.facts}
        def written(table):
            rows = ''.join(f'<tr><td>{n}月</td><td>{row["amount"]}</td></tr>' for n,row in enumerate(table['rows'],1))
            return '<h2>分月预算建议</h2><table><tr><th>月份</th><th>服务费</th></tr>'+rows+'</table>'
        self.assertEqual(report_plan_refs(artifact, [], written(first)), ['first'])
        self.assertEqual(report_plan_refs(artifact, [], written(first)+written(second)), ['first','second'])

    def test_presentation_checks_member_months_and_totals_in_both_orientations(self):
        from analysis_extension.allocation_display import verify_report_tables
        proof = self.verify()
        self.table['allocationEvidence'] = {**proof, 'memberNames': {'A': '检测费'}}
        artifact = {'derivedValues': [self.table]}
        rows = [['月份', '检测费', '合计'], *[[f'{n}月', '10', '10'] for n in range(1, 13)]]
        def page(title, data):
            return '<h2>' + title + '</h2><table>' + ''.join(
                '<tr>' + ''.join('<td>' + str(v) + '</td>' for v in row) + '</tr>' for row in data) + '</table>'
        for grid in (rows, list(zip(*rows))):
            self.assertEqual(24, verify_report_tables(artifact, page('2034年分月建议（元）', grid))[0]['cells'])
        rows[1][1] = '10.07'
        with self.assertRaises(AnalysisError) as mismatch:
            verify_report_tables(artifact, page('2034年分月建议', rows))
        self.assertEqual({'member': '检测费', 'period':'1 月', 'shown':'10.07','expected':'10'}, mismatch.exception.details['coordinate'])
        self.assertEqual([], verify_report_tables(artifact, page('2030年历史实际支出', rows)))
        self.assertEqual([], verify_report_tables(artifact, page('2034年分月建议（万元）', rows)))
        rows[1][1:3] = ['10.00', '11']
        with self.assertRaises(AnalysisError) as mismatch:
            verify_report_tables(artifact, page('2034年分月建议', list(zip(*rows))))
        self.assertEqual('合计', mismatch.exception.details['coordinate']['member'])
        previous = {p:'8' for p in self.months}
        self.table['allocationEvidence']['comparison'] = {'previousAmounts': {'A': previous}}
        differences = [['月份', '检测费'], *[[f'{n}月', '2'] for n in range(1, 13)]]
        self.assertEqual(12, verify_report_tables(artifact, page('两版逐月差异', differences))[0]['cells'])
        ranked = page('与历史版逐项逐月比较：绝对变动最大的一项与月份', differences)
        labeled = ranked.replace('<table>', '<p>逐项逐月差额表（本版减历史版，单位：元）：</p><table>')
        self.assertEqual(12, verify_report_tables(artifact, labeled)[0]['cells'])
        self.assertTrue(verify_report_tables(artifact, ranked))
        with self.assertRaises(AnalysisError):
            verify_report_tables(artifact, labeled.replace('<td>2</td>', '<td>-2</td>'))
        differences[-1][1] = '2.01'
        with self.assertRaises(AnalysisError):
            verify_report_tables(artifact, page('两版逐月差异', differences))
        reverse = [['月份', '检测费'], *[[f'{n}月', '-2'] for n in range(1, 13)]]
        self.assertTrue(verify_report_tables(artifact, page('逐月差额（历史版减新版）', reverse)))
        self.assertEqual([], verify_report_tables(artifact, page('逐月差异率', reverse)))
        summary = [['费用', '月份', '历史版金额（元）', '新版金额（元）'], ['检测费', '7月', '8.00', '10']]
        self.assertTrue(verify_report_tables(artifact, page('最大差额', summary)))
        local_change = [summary[0] + ['差额', '绝对变动'], summary[1] + ['2', '2']]
        self.assertEqual(4, verify_report_tables(artifact, page('最大差额', local_change))[0]['cells'])
        local_change[1][-1] = '4'
        with self.assertRaises(AnalysisError):
            verify_report_tables(artifact, page('最大差额', local_change))
        summary[1][2] = '7.99'
        with self.assertRaises(AnalysisError) as mismatch:
            verify_report_tables(artifact, page('最大差额', summary))
        self.assertEqual('8', mismatch.exception.details['coordinate']['expected'])
        two_versions = [['月份','第一版：历史占比（元）','第二版：每月等额（元）'],['7月','8','10']]
        self.assertEqual(2, verify_report_tables(artifact,page('两个方案逐月对照',two_versions))[0]['cells'])
        two_versions[1][1] = '7'
        with self.assertRaises(AnalysisError) as mismatch:
            verify_report_tables(artifact,page('两个方案逐月对照',two_versions))
        self.assertEqual('8', mismatch.exception.details['coordinate']['expected'])
        self.assertEqual([], verify_report_tables(artifact,page('另一项费用',
            [['费用',*two_versions[0]],['其他费用',*two_versions[1]]])))
        # May and July are displayed. Year-to-date must include January through
        # the displayed month even when intervening rows are absent from the report.
        headers = ['月份', '方案一：历史占比', '方案二：等额', '差额（方案一－方案二）', '累计差额']
        comparison_rows = [headers, ['5月','8','10','-2','-10'], ['7月','8','10','-2','-14']]
        self.assertEqual(8, verify_report_tables(artifact,page('两版分月对比',comparison_rows))[0]['cells'])
        for field, value in [(3, '2'), (4, '-2'), (4, '14')]:
            with self.subTest(field=field, value=value):
                wrong = copy.deepcopy(comparison_rows)
                wrong[2][field] = value
                with self.assertRaises(AnalysisError):
                    verify_report_tables(artifact,page('两版分月对比',wrong))
        comparison_rows[0][-1] = '累计差额（方案二减方案一）'
        comparison_rows[1][-1],comparison_rows[2][-1] = '10','14'
        self.assertTrue(verify_report_tables(artifact,page('两版分月对比',comparison_rows)))
        cumulative = [['科目',*[f'{i}月' for i in range(1,13)],'全年合计'],
                      ['检测费',*[str(-2*i) for i in range(1,13)],'-24']]
        self.assertTrue(verify_report_tables(artifact,page('累计差额（历史版减新版）',cumulative)))
        cumulative[1][-1] = '-156'
        with self.assertRaises(AnalysisError):
            verify_report_tables(artifact,page('累计差额（历史版减新版）',cumulative))
        for title, expected in [('历史版月度预算（按 2030 年实际节奏）','8'), ('2034年新版月度预算','10')]:
            prior_rows = [['检测项目'] + [f'{n}月（元）' for n in range(1,13)], ['检测费'] + ['8']*12]
            if expected == '8':
                self.assertTrue(verify_report_tables(artifact,page(title,prior_rows)))
            else:
                with self.assertRaises(AnalysisError):
                    verify_report_tables(artifact,page(title,prior_rows))

    def test_historical_comparison_binds_delivered_matching_quotas_or_returns_ambiguity(self):
        from analysis_extension.allocation_evidence import referenced_history_plan
        self.window = declared_months('2030年全年', '使用 2030 年全年的实际数')
        december = observation('old2030Y0012', '2030Y0012', '10', scene='ACTUAL')
        self.facts.append(december)
        self.table['inputRefs'].append(december['ref'])
        self.basis['method'] = 'HISTORY_SHARE'
        proof = self.verify()
        source = {**self.table, 'allocationEvidence':proof}
        different = copy.deepcopy(source)
        different['rows'][0]['amount'], different['rows'][1]['amount'] = '9', '11'
        state = {'request':'与历史版比较', 'businessContexts':[{'status':'READY', 'analysisRef':'ana_first:1'}]}
        service = SimpleNamespace(turn=SimpleNamespace(state=state), store=Mock(), owner='owner')
        def stored(owner, ref):
            self.assertEqual('owner', owner)
            return {'analysisRef':ref, 'publicationState':'PUBLISHED','derivedValues':[source if ref == 'ana_first:1' else different]}
        service.store.get_analysis.side_effect = stored
        basis = {**self.basis,'method':'GUIDED'}
        chosen = {'analysisRef':'ana_first:1','outputRef':self.table['derivedId']}
        self.assertEqual(chosen, referenced_history_plan(service, basis, self.facts))
        state['request'] = '跟历史版比，绝对变动最大的是哪个月？'
        self.assertEqual(chosen, referenced_history_plan(service, basis, self.facts))
        from analysis_extension.allocation_evidence import history_plan_reference, task_allocation_window, verified_plan
        followup = '同一个年度额度再按每月等额分摊。保留上一版，比较两个方案。'
        state['request'] = followup
        self.assertEqual(chosen, referenced_history_plan(service, basis, self.facts))
        self.assertEqual('10', history_plan_reference(chosen['analysisRef'],source)['previousAmounts']['A'][self.months[0]])
        self.assertEqual(self.window, task_allocation_window(followup, '2030年', None, self.window))
        with self.assertRaises(AnalysisError):
            task_allocation_window(followup, '2031年', None, self.window)
        self.assertFalse(verified_plan({'derivedValues':[source]}, self.window, [chosen]))
        guided_proof = {**proof,'method':'GUIDED','comparison':chosen}
        self.assertTrue(verified_plan({'derivedValues':[{'allocationEvidence':guided_proof}]}, self.window, [chosen]))
        state['businessContexts'].append({'status':'DIRECT'})
        self.assertIsNone(referenced_history_plan(service, basis, self.facts))
        state['businessContexts'].pop()
        state['request'] = '与历史版比较'
        state['businessContexts'].append({'status':'READY','analysisRef':'ana_second:1'})
        with self.assertRaises(AnalysisError) as ambiguous:
            referenced_history_plan(service, basis, self.facts)
        self.assertEqual(2, len(ambiguous.exception.details['choices']))
        state['request'] += '，使用 ana_first:1'
        self.assertEqual(chosen, referenced_history_plan(service, basis, self.facts))
        state['request'] = '另编一版月度预算'
        self.assertIsNone(referenced_history_plan(service, basis, self.facts))
        state['request'] = '与历史版比较'
        self.assertIsNone(referenced_history_plan(service, basis, [{**self.facts[0], 'value':'121'}]))
        state['request'] = '按同一套年度额度编制，比较与历史版的差异'
        with self.assertRaises(AnalysisError) as scope:
            referenced_history_plan(service, basis, [{**self.facts[0], 'value':'121'}])
        self.assertEqual('ALLOCATION_BASELINE', scope.exception.code)
        self.assertEqual('ana_second:1', scope.exception.details['historyPlans'][0]['baseline']['analysisRef'])
        from analysis_extension.allocation_evidence import report_comparison_view
        guided = {**self.table, 'allocationEvidence': {**self.verify(),'method':'GUIDED'}}
        artifact = {'derivedValues':[guided], 'completionContext':{'userRequest':'与历史版比较，按 ana_first:1'}}
        state.update(request='请重新审核这个版本', businessContexts=[])
        original = copy.deepcopy(artifact)
        view, references = report_comparison_view(service, artifact)
        self.assertEqual(original, artifact)
        comparison = view['derivedValues'][0]['allocationEvidence']['comparison']
        self.assertEqual(chosen['analysisRef'], comparison['analysisRef'])
        self.assertEqual('10', comparison['previousAmounts']['A'][self.months[0]])
        self.assertEqual({guided['derivedId']: chosen}, references)
        published = {**artifact, 'freeDocument': {'allocationBaselines': references}, 'completionContext': {}}
        state['request'] = '请重新审核'
        restored, _ = report_comparison_view(service, published)
        self.assertEqual(comparison, restored['derivedValues'][0]['allocationEvidence']['comparison'])
        self.assertEqual(original['derivedValues'], published['derivedValues'])

    def test_fixed_rule_and_historical_ratio_are_independent_of_free_guidance(self):
        self.basis['rules'] = [{'member':'A','weights':[1]*12,'equalUnitPrice':True}]
        self.assertEqual(0, self.verify()['historyPositions'])
        self.table['rows'][0]['amount'], self.table['rows'][1]['amount'] = '9','11'
        with self.assertRaises(AnalysisError):
            self.verify()
        self.basis.update(rules=[], method='HISTORY_SHARE')
        with self.assertRaises(AnalysisError):
            self.verify()

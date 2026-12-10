from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from analysis_business_tables_test import fact, receipt
from analysis_extension.business_tables import build_tables
from analysis_extension.direct_query_delivery import _column_comparisons
from analysis_extension.member_filters import select_facts
from analysis_extension.models import AnalysisError
from analysis_extension.objectives import merge, pending_members, resolve_dependencies
from analysis_extension.publication import repair_request
from analysis_extension.work_bindings import bind_native, python_bindings
from analysis_fixtures import saved_fixture
from analysis_presentation_fixtures import PresentationCase


class CapabilityTests(TestCase):
    def test_period_comparisons_use_checked_cells_and_keep_subtotal_coverage(self):
        from analysis_extension.direct_query_delivery import _aligned_period_comparison
        from analysis_extension.query_brief_calculation import compute_period_comparisons
        def cell(subject, period, value, coverage='全期金额'):
            return {'subject':subject, 'period':period, 'value':value, 'unit':'元', 'currency':'CNY',
                    'scale':0, 'consistentScale':True, 'coverage':coverage,
                    'amountCoverage':'FULL_PERIOD' if coverage == '全期金额' else 'SUBTOTAL'}
        a, b = '2031J0002', '2031J0003'
        selected = [{'periodCells':[cell('批准额度',a,'90'), cell('批准额度',b,'0')]},
                    {'periodCells':[cell('发生额',b,None), cell('发生额',a,'60','4月、5月小计，6月无数据')]}]
        table, operands = _aligned_period_comparison(selected)
        self.assertIn('60元（4月、5月小计，6月无数据）',table)
        self.assertIn('| 2031年第3季度 | 0元 | 无数据 |', table)
        self.assertEqual(len(operands),3)
        def compare(left, right, op):
            return compute_period_comparisons([{'operation':op,'left':left,'right':right}], operands)[0]
        self.assertIn('30元',compare('G1','G2','DIFFERENCE'))
        self.assertIn('66.67%',compare('G2','G1','PERCENT_OF'))
        self.assertIn('分母为零',compare('G1','G3','PERCENT_OF'))
        operands['G2']['currency']='USD'
        with self.assertRaisesRegex(AnalysisError, '币种'):
            compare('G1','G2','DIFFERENCE')
        self.assertIsNone(_aligned_period_comparison([selected[0], {'periodCells':[cell('另一项',a,'20')]}]))

    def test_brief_checks_scaled_amounts_and_rates_against_their_source_units(self):
        from analysis_extension.query_brief_calculation import unsupported_figures
        figures = [('203882988.32', '元'), ('-337104.01', '元'), ('13.75', '%'), ('1011', '吨')]
        self.assertEqual(unsupported_figures('2026年1—4季度，收入约2.04亿元，毛利额-337,104.01元，比例13.75%。', figures), [])
        self.assertEqual(unsupported_figures('本季仅覆盖10、11月，12月无数据。', figures), [])
        self.assertTrue(unsupported_figures('本季金额分别为10、11元。', figures))
        self.assertEqual(unsupported_figures('全期金额较高，可关注各渠道的差异。', figures), [])
        for text in ('收入约2.24亿元', '收入约2.04亿美元', '销售数量36.55万', '税率13.75元', '金额224000000'):
            with self.subTest(text=text):
                self.assertTrue(unsupported_figures(text, figures))

    def test_thresholds_and_numbered_member_names_are_not_observed_amounts(self):
        from analysis_extension.query_brief_calculation import comparison_thresholds, unsupported_figures
        conditions = comparison_thresholds({'operator': 'AND', 'children': [
            {'operator': 'GT', 'value': '1500', 'targetId': 't1'}, {'operator': 'IS_NULL'}]}, {'t1': {'元'}})
        figures = [('1670.50', '元')]
        self.assertFalse(unsupported_figures('股份单位2的费用高于1,500元，实际为1,670.50元。', figures,
                                            labels=['股份单位2'], thresholds=conditions))
        self.assertTrue(unsupported_figures('股份单位2的实际费用为1,500元。', figures,
                                           labels=['股份单位2'], thresholds=conditions))
        self.assertTrue(unsupported_figures('费用高于1,500美元。', figures, thresholds=conditions))
        self.assertFalse(unsupported_figures('空值不能视为0元。', figures))
        self.assertTrue(unsupported_figures('本期为0元。', figures))

    def test_brief_percentages_use_a_verified_ratio_and_matching_units(self):
        from analysis_extension.query_brief_calculation import _result_figures, unsupported_figures
        inputs = [{'variable': 'v0', 'unit': '元'}, {'variable': 'v1', 'unit': '元'}]
        for expr, value in [('v0/v1', '0.3333333333333333'), ('v0/v1*100', '33.33333333333333'),
                            ('100*(v0-v1)/v1', '33.33333333333333')]:
            self.assertFalse(unsupported_figures('占比33.33%。', _result_figures(expr, inputs, value)))
        self.assertFalse(_result_figures('v0 * 100 / 2', inputs, '100000'))
        self.assertFalse(_result_figures('v0/v1*100', [inputs[0], {**inputs[1], 'unit': '吨'}], '28'))
        self.assertFalse(unsupported_figures('相差3.2个百分点。', _result_figures(
            'v0 - v1', [{**item, 'unit': '%'} for item in inputs], '3.2')))

    def test_executed_filter_matches_the_source_unit_by_logical_target(self):
        from analysis_markdown_delivery_test import query_turn
        from analysis_extension.direct_query_delivery import _table_answer
        from analysis_extension.query_brief_calculation import unsupported_figures
        turn, raw = query_turn([fact('f', {'MD_ORG': '甲'}, '1725.10', unit='元')])
        predicate = {'operator': 'GT', 'value': '1500', 'targetId': 't'}
        raw['data']['valueFilter'] = {'condition': predicate, 'executionStatus': 'EXECUTED', 'batches': []}
        rendered = _table_answer(turn, 'c', raw, False)
        def missing(text):
            return unsupported_figures(text, rendered['briefFigures'], thresholds=rendered['briefThresholds'])
        self.assertFalse(missing('金额超过1,500元。'))
        self.assertTrue(missing('甲的金额为1,500元。'))
        self.assertTrue(missing('金额超过1,500美元。'))
        predicate['targetId'] = 'another'
        rendered = _table_answer(turn, 'c', raw, False)
        self.assertTrue(missing('金额超过1,500元。'))

    def test_adopted_members_and_fresh_query_are_distinct(self):
        turn = SimpleNamespace(state={'turnKey': 'turn'}, service=Mock())
        turn.state['objectives'] = merge(turn.state, [
            {'question': '筛选', 'capability': 'VALUES', 'sourceRef': 'selected'},
            {'question': '构成', 'capability': 'DATA_COMPOSITION', 'membersFromObjective': 1},
            {'question': '对照', 'capability': 'VALUES', 'role': 'REFERENCE', 'sourceRef': 'all'}])
        turn.service.store.get_source_view.side_effect = lambda _, ref: {'sourceRef': ref, 'rowCount': 2}
        resolve_dependencies(turn)
        self.assertEqual(turn.state['objectives'][1]['resolvedMemberSource'], 'selected')
        self.assertEqual(turn.state['objectives'][2]['sourceRef'], 'all')
        self.assertFalse(pending_members(turn.state))
        turn.state['historyReferences'] = [{'use': 'REQUERY', 'role': 'PRIMARY', 'sourceRef': 'selected'}]
        resolve_dependencies(turn)
        self.assertEqual(pending_members(turn.state)[0]['question'], '构成')

    def test_dimension_and_member_are_resolved_as_a_pair(self):
        rows = [{'dimensions': {'A': '01', 'B': '02'}, 'dimensionNames': {'A': '甲', 'B': '甲'}},
                {'dimensions': {'A': '02', 'B': '01'}, 'dimensionNames': {'A': '乙', 'B': '乙'}}]
        scopes = [{'dimensionLabels': {'A': '申请部门', 'B': '承担部门'}}]
        self.assertEqual(select_facts(rows, {'申请部门': '甲', '承担部门': '02'}, scopes), rows[:1])
        self.assertFalse(select_facts(rows, {'申请部门': '01', '承担部门': '01'}, scopes))
        with self.assertRaisesRegex(AnalysisError, '找不到'):
            select_facts(rows, {'A': '不存在'}, scopes)
        with self.assertRaisesRegex(AnalysisError, '未唯一'):
            select_facts(rows, {'部门': '01'}, [{'dimensionLabels': {'A': '部门', 'B': '部门'}}])

    def test_slice_extrema_compare_same_metric_across_organizations(self):
        facts = [fact(str(i), {'MD_ORG': org, 'account': label}, value,
                      dimensionNames={'MD_ORG': org, 'account': label})
                 for i, (org, label, value) in enumerate([
                     ('甲', '工资', '11'), ('乙', '工资', '12'), ('甲', '保险', '8'), ('乙', '保险', '2')])]
        t = build_tables(receipt(facts))[0]
        notes = _column_comparisons(t, t.rows, t.columns)
        self.assertTrue(any('保险' in note and '最低 乙 2' in note and '最高 甲 8' in note for note in notes))

    def test_slice_extrema_separate_aggregate_rows_from_region_members(self):
        from analysis_extension.business_tables import BUDGET_TOTAL_MEMBER
        from analysis_extension.direct_query_delivery import _table_answer
        rows = []
        for offset, year in enumerate(range(2027, 2031)):
            regions = [('east', '东区', 5 + offset), ('west', '西区', 7 + offset),
                       ('north', '北区', 6 + offset), ('south', '南区', 6 + offset)]
            total = sum(quantity for _, _, quantity in regions)
            for region, label, quantity in [*regions, (BUDGET_TOTAL_MEMBER, '合计', total)]:
                dims = {'DATATIME': f'{year}N0001', 'AREA': region, 'ITEM': 'item-a'}
                for key, factor in [('数量', 1), ('成本', 10), ('工时', 3), ('订单量', 2)]:
                    rows.append(fact(f'{year}-{region}-{key}', dims, str(quantity * factor),
                                     measure=key, title=key,
                                     dimensionNames={'AREA': label, 'DATATIME': f'{year}年', 'ITEM': '耗材'}))
        raw = receipt(rows)
        result = _table_answer(SimpleNamespace(service=SimpleNamespace(delivery=None)), 'cap', raw, False)
        self.assertEqual(len(result['sliceComparisons']), 16)
        self.assertIn('耗材', [value for _, value in result['sliceScope']])
        for note in result['sliceComparisons']:
            self.assertNotIn('最高 合计',note)
            self.assertNotIn('最低 合计',note)
        self.assertTrue(any('最高 西区' in n and '最低 东区' in n for n in result['sliceComparisons']))
        self.assertTrue(any('最高 2030' in n and '最低 2027' in n for n in result['sliceComparisons']))
        partial = deepcopy(raw)
        partial['status'] = 'PARTIAL'
        partial['data']['complete'] = False
        self.assertNotIn('sliceComparisons', _table_answer(SimpleNamespace(service=SimpleNamespace(delivery=None)),
                                                           'cap', partial, False))

    def test_multi_measure_receipt_keeps_verified_slices_only_at_the_same_grain(self):
        from analysis_extension.direct_query_delivery import _comparison_answer
        from analysis_extension.business_tables import BUDGET_TOTAL_MEMBER

        sets = []
        for measure, factor in [('数量', 1), ('成本', 2)]:
            rows = [fact(f'{measure}-{q}-{region}',
                         {'DATATIME': f'2029J000{q}', 'REGION': region}, str(value * q * factor),
                         measure=measure, title=measure, dimensionNames={'REGION': label})
                    for q in (1, 2)
                    for region, label, value in [('e', '东区', 2), ('w', '西区', 3), (BUDGET_TOTAL_MEMBER, '合计', 5)]]
            part = receipt(rows)['data']['resultSets'][0]
            part.update(resultSetId=measure, targetId=measure)
            part['context']['target'] = {'formBindingKey':'task/form'}
            sets.append(part)
        raw = receipt([], resultSets=sets)
        plan = {'items':[{'id':k} for k in ('数量','成本')], 'groups':[['数量','成本']]}
        turn = SimpleNamespace(state={}, service=SimpleNamespace(delivery=None))

        def run(data, extra=None):
            sources = {part['targetId']:SimpleNamespace(capture_ref='cap', result_indices=[i], full_receipt=data,
                       selected_receipt={**data, 'data':{**data['data'], 'resultSets':[part]}})
                       for i, part in enumerate(data['data']['resultSets'])}
            with patch('analysis_extension.query_comparison.matching_sources', return_value=sources):
                return _comparison_answer(turn, {**plan, **(extra or {})}, partial=False)

        notes = run(raw)['sliceComparisons']
        self.assertTrue(all(any(measure in n for n in notes) for measure in ('数量', '成本')))
        self.assertFalse(any('最高 合计' in n for n in notes))
        self.assertNotIn('sliceComparisons', run(raw, {'calculationQuote':'计算两项的差额'}))
        for kind in ('other-form', 'other-month', 'missing-row', 'partial'):
            different = deepcopy(raw)
            part = different['data']['resultSets'][1]
            if kind == 'other-form':
                part['context']['target']['formBindingKey'] = 'task/another'
            elif kind == 'other-month':
                part['rows'][0]['dimensions']['DATATIME'] = '2029J0003'
            elif kind == 'missing-row':
                part['rows'].pop()
            else:
                different['data']['complete'] = False
            with self.subTest(kind=kind):
                self.assertNotIn('sliceComparisons', run(different))

    def test_local_binding_does_not_assign_one_output_to_two_tasks(self):
        work = [{'kind': 'COMPUTATION', 'operator': 'SUM', 'taskId': t, 'refs': []} for t in ('a', 'b')]
        op = {'id': 'added', 'operator': 'SUM'}
        result = {'derivedId': 'derived_added', 'sourceFactIds': ['f']}
        bind_native(work, [op], [result])
        self.assertFalse(any(t['refs'] for t in work))
        bind_native(work, [{**op, 'taskId': 'b'}], [result])
        self.assertEqual([t['refs'] for t in work], [[], ['derived_added']])
        plans = [{**t, 'operator': 'PYTHON', 'refs': []} for t in work]
        self.assertEqual(python_bindings(plans, ['final']), plans)
        self.assertEqual(python_bindings(plans[:1], ['final'])[0]['refs'], ['final'])

    def test_new_binding_and_text_edit_validate_atomically(self):
        saved = {'analysisRef': 'base', 'document': {'markdown': '已有结论', 'bindings': []}}
        patch_text = {'op': 'replaceText', 'path': '/document/markdown',
                      'value': {'oldText': '已有结论', 'newText': '已有结论 {{delta}}'}}
        binding = {'op': 'add', 'path': '/document/bindings/-', 'value': {'key': 'delta', 'valueRef': 'derived_delta'}}
        self.assertEqual(repair_request(saved, 'base', [patch_text, binding]),
                         repair_request(saved, 'base', [binding, patch_text]))
        with self.assertRaises(AnalysisError):
            repair_request(saved, 'base', [patch_text])
        self.assertEqual(saved['document']['bindings'], [])


class SavedCalculationTests(PresentationCase):
    async def test_direct_table_can_list_different_measures_and_compare_one_measure_across_periods(self):
        from analysis_extension.query_brief_calculation import compute, compute_slice_amounts
        income = {'table': 'B1', 'column': 'C1', 'operation': 'SUM', 'filters': {'period': 'Q1'}}
        price = {**income, 'column': 'C2'}
        second = {**income, 'filters': {'period': 'Q2'}}
        tables = {'B1': ('cap', 'table', '销售', [('C1', '销售收入'), ('C2', '销售均价')], [('period', '时期')])}
        with self.assertRaises(AnalysisError) as error:
            await compute(None, {'expression': '(v0 + v1) / v2 * 100', 'inputs': [income, price, second]},
                          tables, source_measure_sums=True)
        self.assertEqual(error.exception.code, 'INCOMPARABLE_AMOUNT')
        with patch('analysis_extension.query_brief_calculation.compute', new_callable=AsyncMock) as calculate:
            for choice in ({'presentation': 'TOTAL', 'inputs': [income, price]},
                           {'presentation': 'DIFFERENCE', 'inputs': [income, price]},
                           {'expression': 'v0 + v1', 'inputs': [income, price]}):
                with self.assertRaises(AnalysisError):
                    await compute_slice_amounts(None, choice, {})
            calculate.assert_not_awaited()
            await compute_slice_amounts(None, {'presentation': 'VALUES', 'inputs': [income, price]}, {})
            await compute_slice_amounts(None, {'presentation': 'DIFFERENCE', 'inputs': [second, income]}, {})
            await compute_slice_amounts(None, {'presentation': 'TOTAL', 'inputs': [income]}, {})
        self.assertEqual([(c.args[1]['expression'], c.args[1]['inputs']) for c in calculate.await_args_list],
                         [('v0', [income]), ('v0', [price]), ('v0 - v1', [second, income]), ('v0', [income])])

    async def test_slice_brief_preserves_business_interpretation_and_requires_a_volunteered_ratio(self):
        from analysis_extension.direct_query_delivery import _write_slice_brief
        observation = {'observations': ['S1'], 'calculationKind': 'NONE'}
        result = {'sliceComparisons': ['同一区域的季度收入最高与最低值'], 'sliceScope': [('项目', '耗材')]}
        turn = SimpleNamespace(state={'request': '再看这项业务', 'goal': '查询各渠道收入', 'followupContext': {'mode': 'CONTINUE'}})
        reasons = '渠道之间的差异值得结合销售节奏进一步观察。'
        writer = AsyncMock(return_value=SimpleNamespace(usage=None, content={**observation, 'interpretation': reasons}))
        text, _, error, _ = await _write_slice_brief(turn, writer, {}, result, '原表', True)
        self.assertIsNone(error)
        self.assertIn(reasons, text)
        self.assertIn('查询各渠道收入', writer.await_args.args[1])
        self.assertIn('项目：耗材', writer.await_args.args[1])
        writer = AsyncMock(return_value=SimpleNamespace(usage=None, content={**observation, 'interpretation': '数量为 20 吨。'}))
        text, _, error, _ = await _write_slice_brief(turn, writer, {}, result, '原表', True)
        self.assertIsNone(error)
        self.assertEqual(text, result['sliceComparisons'][0])
        writer = AsyncMock(side_effect=[SimpleNamespace(usage=None, content={**observation, 'interpretation': note})
                                        for note in ('平台占 80%。', reasons)])
        _, _, error, _ = await _write_slice_brief(turn, writer, {}, result, '原表', True)
        self.assertEqual(error, 'UNFINISHED_COMPARISON')

    async def test_slice_filter_repair_receives_the_previous_range_and_actual_member_choices(self):
        from analysis_business_references_test import ValueReferenceTest
        from analysis_extension.direct_query_delivery import _write_slice_brief
        rows = [fact('a', {'MD_ORG': 'U1'}, '40', dimensionNames={'MD_ORG': '甲单位'}, unit='元'),
                fact('b', {'MD_ORG': 'U2'}, '60', dimensionNames={'MD_ORG': '乙单位'}, unit='元')]
        service, turn = ValueReferenceTest().service(receipt(rows))
        turn.service, turn.state = service, {'request': '比较两个单位的费用'}
        source = {'table': 'B1', 'column': 'C1', 'operation': 'SUM'}
        wrong = {'presentation': 'TOTAL', 'inputs': [{**source, 'filters': {'MD_ORG': '未知单位'}}]}
        fixed = {'presentation': 'TOTAL', 'inputs': [{**source, 'filters': {'MD_ORG': 'U1'}}]}
        decision = {'observations': ['S1'], 'calculationKind': 'AMOUNT', 'goal': '查看甲单位的费用'}
        writer = AsyncMock(side_effect=[SimpleNamespace(content=item, usage=None) for item in (decision, wrong, fixed)])
        tables = {'B1': ('cap1', 'T1', '费用', [('C1', '金额')], [('MD_ORG', '单位')])}
        text, _, error, repaired = await _write_slice_brief(turn, writer, tables,
            {'sliceComparisons': ['乙单位费用较高']}, '费用表', True)
        feedback = writer.await_args_list[-1].args[1]
        for token in ('未知单位', 'U1', 'U2', 'MD_ORG', 'TOTAL'):
            self.assertIn(token, feedback)
        self.assertTrue(repaired)
        self.assertIsNone(error)
        self.assertIn('40元', text)

    async def test_slice_subtotal_and_selected_members_use_separate_ranges(self):
        from analysis_business_references_test import ValueReferenceTest
        from analysis_extension.business_tables import build_tables
        from analysis_extension.query_brief_calculation import compute_slice_amounts, slice_filter_guide
        rows = [fact(k, {'MD_ORG':k}, value, dimensionNames={'MD_ORG':label}, unit='元')
                for k, value, label in [('00000000','100','合计'), ('U1','40','东区'), ('U2','60','西区')]]
        data = receipt(rows)
        service, turn = ValueReferenceTest().service(data)
        turn.service = service
        native_table, = build_tables(data)
        self.assertIn('00000000', ' '.join(slice_filter_guide(native_table)))
        sources = {'B1': ('cap1', 'T1', '经营费用', [('C1','预算额')], [('MD_ORG','机构')])}
        source = {'table':'B1','column':'C1','operation':'SUM'}
        for members in ('00000000', ['U1','U2']):
            text = await compute_slice_amounts(turn, {'presentation':'TOTAL', 'inputs':[
                {**source,'filters':{'MD_ORG':members}}]}, sources)
            self.assertIn('100元', text[0][0])
        with self.assertRaises(AnalysisError) as mixed:
            await compute_slice_amounts(turn, {'presentation':'TOTAL','inputs':[source]}, sources)
        self.assertEqual(mixed.exception.code, 'TOTAL_DETAIL_OVERLAP')

    async def test_slice_selection_cannot_drop_an_extra_percentage_while_repairing(self):
        from analysis_extension.direct_query_delivery import _write_slice_brief
        generate = AsyncMock(side_effect=[SimpleNamespace(usage=None,content=v) for v in [
            {'observations':['bad'],'calculationKind':'PERCENT','goal':'甲占乙的比例'},
            {'observations':['S1'],'calculationKind':'NONE'}]])
        text,_,error,corrected = await _write_slice_brief(SimpleNamespace(state={'request':'查所有产品销售'}),
            generate,{}, {'sliceComparisons':['东区同一产品的季度最低与最高值']}, '原表', True)
        self.assertEqual(error,'UNFINISHED_COMPARISON')
        self.assertTrue(corrected)
        self.assertIn('尚未完成',text)

    async def test_complete_empty_comparison_can_explain_why_a_difference_is_unavailable(self):
        from analysis_extension.direct_query_delivery import _write_brief
        turn = SimpleNamespace(state={'request':'分别列出两家单位的费用'},
            service=SimpleNamespace(review_budget=SimpleNamespace(call_timeout_seconds=2)))
        base = {'material':'甲为100元，乙无数据。','rows':2,'briefFigures':[(100,'元')]}
        note = '乙无数据，无法计算两家之间的差额。'
        for supplied, expected in [(note,'DIRECT'),(None,'PARTIAL')]:
            with self.subTest(supplied=supplied):
                result = {**base, 'verifiedComparisonNote':supplied}
                model = AsyncMock(return_value=SimpleNamespace(content={'summary':'实际为999元。'},usage=None))
                with patch('analysis_extension.direct_query_delivery.record_timing'):
                    text, _, status = await _write_brief(turn,SimpleNamespace(model=SimpleNamespace(
                        generate_structured_output=model)),result)
                self.assertEqual(status,expected)
                self.assertNotIn('999',text)
                if supplied:
                    self.assertIn(note,text)

    async def test_complete_multiform_point_read_preserves_any_outstanding_calculation(self):
        from analysis_extension.direct_query_delivery import _write_brief
        turn = SimpleNamespace(state={'request': '查询该项费用的预计数', 'mode': 'DIRECT'},
                               service=SimpleNamespace(review_budget=SimpleNamespace(call_timeout_seconds=2)))
        source = {'material':'主表 100 元，补充表无数据。', 'rows':2, 'briefFigures':[(100, '元')],
                  'completePointLookup':True}
        cases = [('预计费用为 999 元。', '', 'DIRECT'),
                 ('主表预计 100 元。', '100', 'DIRECT'),
                 ('该项占比为 98%。', '尚未核实', 'PARTIAL')]
        for content, expected, status in cases:
            model = AsyncMock(return_value=SimpleNamespace(content={'summary':content}, usage=None))
            with self.subTest(content=content), patch('analysis_extension.direct_query_delivery.record_timing'):
                suffix, _, actual = await _write_brief(turn, SimpleNamespace(model=SimpleNamespace(
                    generate_structured_output=model)), source)
                self.assertEqual(actual, status)
                self.assertNotIn('999', suffix)
                if expected:
                    self.assertIn(expected, suffix)
                else:
                    self.assertEqual(suffix, '')

    def test_point_comparison_uses_distinct_metrics_with_the_same_unit_and_currency(self):
        from analysis_extension.direct_query_delivery import _point_comparison_note
        def point(label, value, unit='元', currency='CNY'):
            return SimpleNamespace(single_value_target=label, facts=[{'value':value,'unit':unit,'valueState':'PRESENT',
                'dimensions':{'MD_CURRENCY':currency}}])
        a,b=point('收入','72'),point('利润','32')
        self.assertEqual(_point_comparison_note([b,a]), '按查询值从高到低，收入为 72元，利润为 32元。')
        for other in (point('收入','32'),point('收益率','32','%'),point('利润','32',currency='USD')):
            self.assertIsNone(_point_comparison_note([a,other]))

    async def test_scalar_comparison_calculates_optional_rates_and_keeps_them_during_correction(self):
        from analysis_business_references_test import ValueReferenceTest
        from analysis_extension.direct_query_delivery import _write_brief
        data = receipt([fact('a',{},'50')])
        data['data']['resultSets'].append({**data['data']['resultSets'][0],'resultSetId':'s2','rows':[fact('b',{},'200')]})
        service, turn = ValueReferenceTest().service(data)
        turn.service, turn.state = service, {'request':'比较两项金额'}
        service.review_budget = SimpleNamespace(call_timeout_seconds=2)
        note = '乙为200元，甲为50元。'
        source = {'material':note,'rows':2,'verifiedComparisonNote':note,'pointComparison':True,
                  'briefTables':[('cap1','T1','甲',[('C1','金额')],[]),('cap1','T2','乙',[('C1','金额')],[])]}
        ratio = {'operation':'PERCENT_OF','left':'B1','right':'B2'}
        wrong = {**ratio,'right':'B1'}
        for selections, expected, evidence in [([[]],'DIRECT',note),([[ratio]],'DIRECT','25.00%'),
                                               ([[wrong],[ratio]],'DIRECT','25.00%'),([[wrong],[]],'PARTIAL','尚未完成')]:
            with self.subTest(selections=selections):
                model = AsyncMock(side_effect=[SimpleNamespace(content={'calculations':v},usage=None) for v in selections])
                with patch('analysis_extension.direct_query_delivery.record_timing'):
                    text,_,status = await _write_brief(turn,SimpleNamespace(model=SimpleNamespace(
                        generate_structured_output=model)),source)
                self.assertEqual((status,model.await_count),(expected,len(selections)))
                self.assertIn(evidence,text)

    async def test_direct_brief_corrects_an_unverified_total_using_the_delivered_rows(self):
        from analysis_business_references_test import ValueReferenceTest
        from analysis_extension.direct_query_delivery import _write_brief
        values = [('甲', '72000'), ('乙', '32000')]
        facts = [fact(str(i), {'MD_ORG': name}, value, dimensionNames={'MD_ORG': name}, unit='元')
                 for i, (name, value) in enumerate(values)]
        service, turn = ValueReferenceTest().service(receipt(facts))
        turn.service = service
        turn.state = {'request': '查这两个单位的费用'}
        service.review_budget = SimpleNamespace(call_timeout_seconds=2)
        rows = {'material': '| 单位 | 费用（元） |\n| 甲 | 72,000 |\n| 乙 | 32,000 |', 'rows': 2,
                'briefFigures': [(v, '元') for _, v in values],
                'briefTables': [('cap1', 'T1', '费用', [('C1', '费用（元）')], [('MD_ORG', '单位')])]}
        incorrect = SimpleNamespace(content={'summary': '费用合计11.4万元。'}, usage=None)
        plan = {'expression': 'v0', 'inputs': [{'table': 'B1', 'column': 'C1', 'operation': 'SUM'}]}
        proposed = SimpleNamespace(content={'summary': '甲的费用较高。', 'calculation': plan}, usage=None)
        for responses, expected, count in (([incorrect, proposed], 'DIRECT', 2),
                                           ([incorrect, incorrect], 'PARTIAL', 2),
                                           ([SimpleNamespace(content={'summary': '甲的费用为72,000元。'}, usage=None)], 'DIRECT', 1)):
            model = AsyncMock(side_effect=responses)
            agent = SimpleNamespace(model=SimpleNamespace(generate_structured_output=model))
            with patch('analysis_extension.direct_query_delivery.record_timing'):
                text, _, status = await _write_brief(turn, agent, rows)
            self.assertEqual((status, model.await_count), (expected, count))
            self.assertNotIn('11.4万元', text)
            if expected == 'DIRECT' and count == 2:
                self.assertIn('104,000元', text)

    async def test_invalid_extra_calculation_requires_a_successful_repair(self):
        from analysis_business_references_test import ValueReferenceTest
        from analysis_extension.direct_query_delivery import _write_brief
        facts = [fact(name, {'MD_ORG': name}, value, dimensionNames={'MD_ORG': name}, unit='元')
                 for name, value in [('甲', '30'), ('乙', '70')]]
        service, turn = ValueReferenceTest().service(receipt(facts))
        turn.service, turn.state = service, {'request': '查单位费用', 'mode':'DIRECT'}
        service.review_budget = SimpleNamespace(call_timeout_seconds=2)
        rows = {'material':'甲 30 元，乙 70 元。', 'rows':2, 'briefFigures':[(30,'元'),(70,'元')],
                'briefTables':[('cap1','T1','费用',[('C1','费用')],[('MD_ORG','单位')])]}
        source = {'table':'B1','column':'C1','operation':'SUM'}
        ratio = {'expression':'v0 / v1 * 100','inputs':[{**source,'filters':{'MD_ORG':'甲'}},source]}
        broken = {**ratio, 'inputs':[{**source,'table':'unknown'},source]}
        initial = {'summary':'甲的占比为 99%。', 'calculation':broken}
        for retry, status, fragment in [({'summary':'甲为30元。'}, 'PARTIAL', '尚未完成'),
                ({'summary':'重新计算占比。','calculation':ratio}, 'DIRECT', '30%')]:
            model = AsyncMock(side_effect=[SimpleNamespace(content=v, usage=None) for v in (initial,retry)])
            with self.subTest(retry=retry), patch('analysis_extension.direct_query_delivery.record_timing'):
                suffix,_,actual = await _write_brief(turn,SimpleNamespace(model=SimpleNamespace(
                    generate_structured_output=model)),rows)
                self.assertEqual(actual,status)
                self.assertIn(fragment,suffix)
                self.assertNotIn('99%',suffix)
                self.assertEqual(model.await_count,2)
        empty = {'summary':'没有可用的实际金额。', 'calculation':ratio}
        model = AsyncMock(side_effect=[SimpleNamespace(content=v, usage=None) for v in (empty, {'summary':'原值已列出。'})])
        with patch('analysis_extension.query_brief_calculation.compute', side_effect=AnalysisError(
                'NON_NUMERIC_TABLE_CELL', '所选单元格没有可用数值。')), patch('analysis_extension.direct_query_delivery.record_timing'):
            suffix,_,status = await _write_brief(turn,SimpleNamespace(model=SimpleNamespace(
                generate_structured_output=model)),rows)
        self.assertEqual(status,'DIRECT')
        self.assertIn('所选单元格没有可用数值',suffix)

    async def test_checked_period_table_retains_a_finished_calculation_if_the_brief_fails(self):
        from analysis_extension.direct_query_delivery import _write_brief
        from analysis_business_references_test import ValueReferenceTest
        facts = [fact(name, {'MD_ORG':name}, amount, dimensionNames={'MD_ORG':name},unit='元')
                 for name, amount in [('A','10'),('B','20')]]
        service, turn = ValueReferenceTest().service(receipt(facts))
        turn.service, turn.state = service, {'request':'按期列出金额和有值月份', 'mode':'DIRECT'}
        service.review_budget = SimpleNamespace(call_timeout_seconds=2)
        tables = {'rows':2, 'material':'来源列出 10 元和 20 元。', 'briefFigures':[(10,'元'),(20,'元')],
                  'briefTables':[('cap1','T1','费用',[('C1','费用')],[('MD_ORG','单位')])]}
        calc = {'expression':'v0','inputs':[{'table':'B1','column':'C1','operation':'SUM'}]}
        first = SimpleNamespace(content={'summary':'合计为 333 元。','calculation':calc}, usage=None)
        for ready, promised, status in [(True,'333 元','DIRECT'),(False,'333 元','PARTIAL'),(True,'85%','PARTIAL')]:
            model = AsyncMock(side_effect=[first,SimpleNamespace(content={'summary':promised},usage=None),
                                           ValueError('模型摘要不可用')])
            with self.subTest(ready=ready, promised=promised), patch('analysis_extension.direct_query_delivery.record_timing'):
                suffix,_,actual = await _write_brief(turn,SimpleNamespace(model=SimpleNamespace(
                    generate_structured_output=model)),{**tables,'completePeriodGroups':ready})
                self.assertEqual(actual,status)
                self.assertNotIn('333', suffix)
                if ready and status=='DIRECT':
                    self.assertIn('30', suffix)
                self.assertEqual(model.await_count,3)

    async def test_writer_can_publish_checked_results_or_complete_an_extra_ratio(self):
        from analysis_business_references_test import ValueReferenceTest
        from analysis_extension.direct_query_delivery import _write_brief
        facts = [fact(name, {'MD_ORG': name}, value, dimensionNames={'MD_ORG': name}, unit='元')
                 for name, value in [('甲', '72000'), ('乙', '32000')]]
        service, turn = ValueReferenceTest().service(receipt(facts))
        turn.service, turn.state = service, {'request': '查这两个单位的费用'}
        service.review_budget = SimpleNamespace(call_timeout_seconds=2)
        rows = {'material': '甲 72,000 元，乙 32,000 元', 'rows': 2,
                'briefFigures': [('72000', '元'), ('32000', '元')],
                'briefTables': [('cap1', 'T1', '管理费用', [('C1', '费用')], [('MD_ORG', '单位')])]}
        total = {'table': 'B1', 'column': 'C1', 'operation': 'SUM'}
        plan = {'expression': 'v0', 'inputs': [total]}
        ratio = {'expression': 'v0 / v1 * 100', 'decimalPlaces': 2,
                 'inputs': [{**total, 'filters': {'MD_ORG': '甲'}}, total]}
        for draft, decision, expected, value in [
                ('合计12万元。', {'action': 'PUBLISH'}, 'DIRECT', '104,000元'),
                ('甲占了60%。', {'action': 'CALCULATE', 'calculation': ratio}, 'DIRECT', '69.23%'),
                ('甲占了60%。', {'action': 'PUBLISH'}, 'PARTIAL', '补充运算尚未完成'),
                ('甲占了60%。', {'action': 'CALCULATE', 'calculation': plan}, 'PARTIAL', '补充运算尚未完成')]:
            with self.subTest(draft=draft, decision=decision):
                responses = [{'summary': '请核对合计。', 'calculation': plan}, {'summary': draft}, decision]
                model = AsyncMock(side_effect=[SimpleNamespace(content=item, usage=None) for item in responses])
                with patch('analysis_extension.direct_query_delivery.record_timing'):
                    text, _, status = await _write_brief(turn, SimpleNamespace(model=SimpleNamespace(
                        generate_structured_output=model)), rows)
                self.assertEqual((status, model.await_count), (expected, 3))
                self.assertIn(value, text)
                self.assertNotIn(draft, text)
                self.assertIn('104,000元', text)
                if '60%' in draft:
                    schema = model.await_args.kwargs['structured_model']
                    self.assertEqual(schema['properties']['action']['enum'], ['CALCULATE'])

    async def test_brief_calculates_a_nonterminating_percentage_without_an_extra_model_call(self):
        from analysis_business_references_test import ValueReferenceTest
        from analysis_extension.query_brief_calculation import compute, unsupported_figures
        values = [('甲', '10'), ('乙', '20')]
        facts = [fact(str(i), {'MD_ORG': name}, value, dimensionNames={'MD_ORG': name}, unit='元')
                 for i, (name, value) in enumerate(values)]
        service, turn = ValueReferenceTest().service(receipt(facts))
        turn.service = service
        tables = {'B1': ('cap1', 'T1', '费用', [('C1', '费用（元）')], [('MD_ORG', '单位')])}
        total = {'table': 'B1', 'column': 'C1', 'operation': 'SUM'}
        request = {'expression': 'v0 / v1 * 100', 'inputs': [{**total, 'filters': {'MD_ORG': '甲'}}, total]}
        for args in (request, {**request, 'decimalPlaces': 2}):
            figures = []
            await compute(turn, args, tables, figures=figures)
            self.assertFalse(unsupported_figures('占比33.33%。', figures))
            self.assertTrue(unsupported_figures('占比36.67%。', figures))

    async def test_batched_comparison_uses_capture_table_refs_in_any_display_order(self):
        from analysis_business_references_test import ValueReferenceTest
        from analysis_markdown_delivery_test import query_turn
        from analysis_extension.direct_query_delivery import source_answer
        from analysis_extension.query_brief_calculation import compute
        from analysis_extension.query_comparison import make_plan

        turn, raw = query_turn([])
        plan = make_plan(turn, {'items': [{'terms': ['甲项']}, {'terms': ['乙项']}, {'terms': ['丙项']}]})
        keys = [item['id'] for item in plan['items']]
        data = raw['data']
        data['targets'] = [{'id': key} for key in keys]
        template = data['resultSets'][0]
        data['resultSets'] = [{**template, 'targetId': key, 'resultSetId': f's{i}', 'rows': rows}
                              for i, (key, rows) in enumerate(zip(keys, [[], [fact('b', {}, '7')], [fact('c', {}, '19')]]))]
        saved = turn.service.store.get_capture(None, 'c')
        saved['turnKey'] = 'turn'
        plan.update(groups=[[keys[2], keys[0], keys[1]]], runs=[{'items': keys, 'refs': ['c']}])
        turn.state.update(turnKey='turn', comparisonPlan=plan)
        with patch('analysis_extension.adapters.budget_v2.receipt_from_capture', return_value=raw):
            delivery = source_answer(turn)
        selected = {f'B{i}': table for i, table in enumerate(delivery['briefTables'], 1)}
        self.assertEqual([table[1] for table in selected.values()], ['T3', 'T2'])
        service, _ = ValueReferenceTest().service(raw)
        turn.service = service
        result = await compute(turn, {'expression': 'v0 - v1', 'inputs': [
            {'table': label, 'column': 'C1', 'operation': 'SUM'} for label in selected]}, selected)
        self.assertTrue(result.endswith('v0 - v1 = 12'), result)

    async def test_optional_brief_calculation_preserves_the_source_and_its_explanation(self):
        from analysis_extension.direct_query_delivery import _write_brief
        turn = SimpleNamespace(state={'request': '比较数量'}, service=SimpleNamespace(review_budget=SimpleNamespace(call_timeout_seconds=20)))
        data = {'material': '| 单位甲 | 12 |\n| 单位乙 | 10 |', 'rows': 2,
                'briefTables': [('cap', 'T1', '数量表', [('C1', '数量')], [('DEPT', '部门')])]}
        calculation = {'expression': 'v0', 'inputs': [{'table': 'B1', 'column': 'C1', 'operation': 'MAX'}]}
        initial = SimpleNamespace(content={'summary': '单位甲的数量更高。', 'calculation': calculation}, usage=None)
        checked = SimpleNamespace(content={'summary': '单位甲的数量最高，为12。'}, usage=None)
        for calculator, followup, expected in [(AnalysisError('EMPTY_RANGE', '此范围为空'), initial, initial),
                                                ('12', checked, checked), ('12', RuntimeError('模型不可用'), initial)]:
            model = AsyncMock(side_effect=[initial, followup])
            agent = SimpleNamespace(model=SimpleNamespace(generate_structured_output=model))
            turn.state.update(goal='查询上轮对象的全年预算', followupContext={'mode':'CONTINUE'})
            with patch('analysis_extension.query_brief_calculation.compute', new_callable=AsyncMock) as compute, \
                    patch('analysis_extension.direct_query_delivery.record_timing'):
                if isinstance(calculator, Exception):
                    compute.side_effect = calculator
                else:
                    compute.return_value = calculator
                text, _, status = await _write_brief(turn, agent, data)
            self.assertEqual(status, 'DIRECT')
            self.assertIn(expected.content['summary'], text)
            self.assertEqual(model.await_count, 2)
            for call in model.await_args_list:
                self.assertIn(data['material'], call.args[0][1].content[0].text)
                self.assertIn('查询上轮对象的全年预算', call.args[0][1].content[0].text)
            if isinstance(calculator, AnalysisError):
                texts = [m.content[0].text for m in model.await_args_list[-1].args[0]]
                self.assertIn('原表已成功取得', texts[0])
                self.assertNotIn(str(calculator), texts[1])
            schema = model.await_args_list[0].kwargs['structured_model']
            self.assertIn('summary', schema['required'])
            selectors = schema['properties']['calculation']['properties']['inputs']['items']['properties']
            self.assertEqual(selectors['table']['enum'], ['B1'])
            self.assertEqual(list(selectors['filters']['properties']), ['DEPT'])

    async def test_complete_ranking_survives_optional_commentary_but_requested_rates_still_need_results(self):
        from analysis_extension.direct_query_delivery import _write_brief
        turn = SimpleNamespace(state={'mode':'DIRECT','request':'各单位金额降序列出'},service=SimpleNamespace(
            review_budget=SimpleNamespace(call_timeout_seconds=10)))
        rows = {'material':'| 甲 | 30 |' + '\n| 乙 | 15 |','rows':2, 'briefFigures':[], 'verifiedRanking':True}
        agent = SimpleNamespace(model=SimpleNamespace(generate_structured_output=AsyncMock(side_effect=RuntimeError('unavailable'))))
        with patch('analysis_extension.direct_query_delivery.record_timing'):
            self.assertEqual((await _write_brief(turn,agent,rows))[::2], ('','DIRECT'))
            turn.state['request'] += '并算出各单位占比'
            self.assertEqual((await _write_brief(turn,agent,rows))[2], 'PARTIAL')

    async def test_brief_calculates_only_from_the_delivered_table_and_reports_ties(self):
        from analysis_business_references_test import ValueReferenceTest
        from analysis_extension.query_brief_calculation import compute
        records = [fact(str(i), {'MD_ORG': k}, v, dimensionNames={'MD_ORG': k}) for i, (k, v) in
                   enumerate([('甲', '120.00'), ('乙', '130.00'), ('丙', '120.00')])]
        service, turn = ValueReferenceTest().service(receipt(records))
        turn.service = service
        request = {'expression': 'v0', 'inputs': [{'table': 'B1', 'column': 'C1', 'operation': 'MIN'}]}
        tables = {'B1': ('cap1', 'T1', '来源表', [('C1', '金额（元）')], [('MD_ORG', '组织机构')])}
        text = await compute(turn, request, tables)
        for expected in ('120', '甲', '丙'):
            self.assertIn(expected, text)
        self.assertNotIn('乙', text)
        request['inputs'][0]['table'] = 'another'
        with self.assertRaisesRegex(AnalysisError, '不在本次查询'):
            await compute(turn, request, tables)

    async def test_successful_script_can_rebind_without_execution(self):
        capture, selectors, scope = saved_fixture(self.store, ('10', '12'))
        built = await self.service.build([capture], selectors, scope, [], 'start')
        plan = [{'kind': 'COMPUTATION', 'operator': 'PYTHON', 'taskId': 'w1', 'title': '两项合计', 'refs': ['wrong']}]
        script = 'result=[{"name":"amount","label":"合计","value":"22","unit":"元","inputRefs":[x["ref"] for x in inputs]}]'
        with self.assertRaises(AnalysisError) as failure:
            await self.service.python(inputSetRef=built['inputSetRef'], workPlan=plan, code=script,
                                      purpose='计算合计', requestKey='run')
        self.assertEqual(failure.exception.details['executionStatus'], 'COMPLETED')
        run_ref = failure.exception.details['pythonRunRef']
        corrected = deepcopy(plan)
        corrected[0]['refs'] = []
        with patch('analysis_extension.python_analysis.execute_python', side_effect=AssertionError('unexpected rerun')):
            with self.assertRaises(AnalysisError) as retried:
                await self.service.python(retryOfRunRef=run_ref, code=script, purpose='计算合计', requestKey='retry')
            self.assertEqual(retried.exception.details['recovery']['registerRunRef'], run_ref)
            result = await self.service.python(registerRunRef=run_ref, workPlan=corrected, answerOutputs=['amount'], requestKey='bind')
            repeat = await self.service.python(registerRunRef=run_ref, workPlan=corrected, answerOutputs=['amount'], requestKey='bind')
        self.assertEqual(result['analysisRef'], repeat['analysisRef'])
        self.assertEqual(result['completion']['items'][0]['state'], 'READY')

    async def test_python_output_and_source_task_can_be_registered_after_an_invalid_source_operator(self):
        capture, selectors, scope = saved_fixture(self.store, ('10', '12'))
        source = {'taskId':'source', 'kind':'VALUES', 'title':'逐期来源', 'refs':[]}
        built = await self.service.build([capture], selectors, scope, [], 'source', workPlan=[source])
        script = 'result=[{"name":"amount","label":"合计","value":"22","unit":"元","inputRefs":[x["ref"] for x in inputs]}]'
        invalid_source = {**source, 'operator':'PYTHON', 'refs':['amount']}
        with patch('analysis_extension.python_analysis.execute_python', side_effect=AssertionError('unexpected execution')):
            with self.assertRaises(AnalysisError) as early:
                await self.service.python(inputSetRef=built['inputSetRef'], workPlan=[invalid_source], code=script,
                                          purpose='计算合计', requestKey='bad-kind')
        self.assertEqual(early.exception.code, 'INVALID_WORK_PLAN')
        self.assertEqual(early.exception.details['expectedKind'], 'VALUES')
        calc = {'taskId':'sum', 'kind':'COMPUTATION', 'operator':'PYTHON', 'title':'各期合计', 'refs':['unknown']}
        with self.assertRaises(AnalysisError) as registration:
            await self.service.python(inputSetRef=built['inputSetRef'], workPlan=[calc], code=script,
                                      purpose='计算合计', requestKey='legacy-run')
        run_ref = registration.exception.details['pythonRunRef']
        run = self.store.get_python_run(self.service.owner, run_ref)
        run['registrationPlan'] = [invalid_source]
        self.store.save_python_run(self.service.owner, run_ref, run)
        facts = self.store.get_analysis(self.service.owner, built['analysisRef'])['facts']
        corrected = [{**source, 'refs':[f['factId'] for f in facts]}, {**calc, 'refs':['amount']}]
        with patch('analysis_extension.python_analysis.execute_python', side_effect=AssertionError('unexpected rerun')):
            with self.assertRaisesRegex(AnalysisError, '保留原工作项'):
                await self.service.python(registerRunRef=run_ref, workPlan=corrected[1:], requestKey='drop-source')
            result = await self.service.python(registerRunRef=run_ref, workPlan=corrected, answerOutputs=['amount'], requestKey='repair')
        by_id = {t['taskId']:t for t in self.store.get_analysis(self.service.owner,result['analysisRef'])['plan']['workPlan']}
        self.assertEqual(by_id['source']['refs'], corrected[0]['refs'])
        self.assertEqual(by_id['sum']['refs'], [run['outputs'][0]['derivedId']])

    async def test_registered_source_task_survives_script_rebinding(self):
        capture, selectors, scope = saved_fixture(self.store, ('10', '12'))
        source = {'taskId': 'values', 'title': '来源数据', 'kind': 'VALUES', 'refs': []}
        built = await self.service.build([capture], selectors, scope, [], 'source', workPlan=[source])
        script = 'result=[{"name":"amount","label":"合计","value":"22","unit":"元","inputRefs":[x["ref"] for x in inputs]}]'
        calc = {'kind': 'COMPUTATION', 'operator': 'PYTHON', 'taskId': 'sum', 'title': '合计', 'refs': ['amount']}
        conflict = {**calc, 'taskId': 'values'}
        with patch('analysis_extension.python_analysis.execute_python', side_effect=AssertionError('unexpected execution')):
            with self.assertRaises(AnalysisError) as early:
                await self.service.python(inputSetRef=built['inputSetRef'], workPlan=[conflict, calc], code=script,
                                          purpose='计算合计', requestKey='invalid')
        self.assertEqual(early.exception.details['registeredKind'], 'VALUES')

        with self.assertRaises(AnalysisError) as completed:
            await self.service.python(inputSetRef=built['inputSetRef'], workPlan=[{**calc, 'refs': ['unknown']}],
                                      code=script, purpose='计算合计', requestKey='legacy')
        ref = completed.exception.details['pythonRunRef']
        old = self.store.get_python_run(self.service.owner, ref)
        old['registrationPlan'].insert(0, conflict)
        self.store.save_python_run(self.service.owner, ref, old)
        with patch('analysis_extension.python_analysis.execute_python', side_effect=AssertionError('unexpected rerun')):
            with self.assertRaisesRegex(AnalysisError, '保留原工作项'):
                await self.service.python(registerRunRef=ref, workPlan=[source], requestKey='dropped-computation')
            result = await self.service.python(registerRunRef=ref, workPlan=[calc], requestKey='recovered')
        artifact = self.store.get_analysis(self.service.owner, result['analysisRef'])
        tasks = {t['taskId']: t for t in artifact['plan']['workPlan']}
        self.assertEqual(tasks['values']['kind'], 'VALUES')
        self.assertEqual(tasks['sum']['refs'], [old['outputs'][0]['derivedId']])

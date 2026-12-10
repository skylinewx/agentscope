"""Simulate monthly preparation using immutable application receipts, without any service calls."""
from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, AsyncMock
from analysis_presentation_fixtures import PresentationCase, calendar_reply
from analysis_extension.turn_completion import TurnCompletion

from analysis_extension.allocation_calendar import annual_request, calendar_request, read_calendar
from analysis_extension.models import digest

from analysis_extension.allocation_evidence import (allocation_operand_window, declared_months, estimate_notes, frozen_history_window, plan_for_reference,
    requested_allocation_history, task_allocation_window, verified_plan, verify_allocation)
from analysis_extension.allocation_history_display import historical_actuals, history_markdown, missing_history_tables
from analysis_extension.allocation_material import named_plan_requests
from analysis_extension.condition_context import allocation_period_batch, bind_allocation_scenario
from analysis_extension.dimension_scopes import declared_scenario_targets
from analysis_extension.budget_allocation import allocate_periods, historical_month_weights
from analysis_extension.models import AnalysisError
from analysis_extension.monthly_plan import compile_plan
from analysis_extension.python_products import products
from analysis_extension.python_program import evaluate
from analysis_extension.query_comparison import _check_prior_item_coverage


def segment(year, scene, first=1, last=12):
    def point(month):
        return {'type': 'MONTH', 'year': year, 'period': month}
    return {'scenario': scene, 'periodRequest': {'kind': 'RANGE', 'start': point(first), 'end': point(last)}}


def source_calendar(intent):
    # Simulated application metadata. Custom-calendar cases below supply literal, irregular codes.
    result = {}
    requests = [calendar_request(s) for s in intent.get('referencePeriods', [])]
    if year := intent.get('quotaYear'):
        requests.append(annual_request(year))
    capture, response = calendar_reply(requests)
    for request, item in zip(requests, response['periodResolutions']):
        result[digest(request)] = {**item, 'request': request, 'captureRef': capture}
    return result


def declare(parts, method='HISTORY_SHARE', **plan_fields):
    intent = {'referencePeriods': parts, 'plans': [{'id': 'p', 'method': method, **plan_fields}],
              'quotaYear': '2029', 'scope': 'FORM_COMPONENTS'}
    return task_allocation_window('编制2029年巡检费预算', None, None, None, intent=intent, metric='巡检费', calendar_receipts=source_calendar(intent))


def receipt(period, scenario, value):
    return {'ref': period + '/' + scenario, 'bindingRef': '费用表', 'measureCode': 'JE', 'unit': '元',
            'dimensions': {'DATATIME': period, 'MD_SCENE': scenario, 'MD_ORG': 'U', 'fee': 'F'},
            'dimensionNames': {'fee': '巡检费'}, 'value': None if value is None else str(value),
            'valueState': 'NULL' if value is None else 'PRESENT'}


def calculate(window, rows, **extra):
    facts = [receipt('2029N0001', 'BUDGET', 1200), *rows]
    spec = {'annualPeriod': '2029N0001', 'annualScenario': 'BUDGET', 'memberDimension': 'fee', 'members': ['F'],
            'method': window['plans'][0]['method'], 'planId': 'p', 'places': 0, **extra}
    basis, code = compile_plan(spec, window, facts)
    refs = {r['ref']: r for r in facts}
    tables = products(evaluate(code, facts, None), refs, list(refs), 'owner', 'run')
    table, = tables
    proof = verify_allocation(basis, window, facts, tables)
    table['allocationEvidence'] = proof
    artifact = {'derivedValues': tables, 'pythonRuns': [{'runRef': table['pythonRunRef'], 'allocation': basis, 'inputRecords': facts}]}
    return artifact, proof, [Decimal(row['values']['m1']) for row in table['rows']]


class ReferencePeriodSimulation(TestCase):
    def test_income_plan_uses_confirmed_forecast_balance_only_for_empty_month(self):
        question = '按前三季实际和第四季预计拆新年度预算。预计空时用全年预计余额。'
        last = segment(2028, '预计', 10, 12)
        last['emptyForecastBasis'] = '预计空时用全年预计余额'
        intent = {'referencePeriods':[segment(2028, '实际', 1, 9), last],
                  'quotaYear':'2029', 'plans':[{'id':'p', 'method':'HISTORY_SHARE'}]}
        window = task_allocation_window(question, None, None, None, intent=intent, calendar_receipts=source_calendar(intent))
        annual = {**receipt('2028N0001', 'FORECAST', 1500), 'periodAggregation':{'method':'SUM', 'ruleSource':'表内期间构成'}}
        rows = [receipt(f'2028Y{m:04d}', 'ACTUAL' if m <= 9 else 'FORECAST', None if m == 10 else 100) for m in range(1, 13)]
        artifact, proof, values = calculate(window, [annual, *rows])
        self.assertEqual(proof['forecastBalances']['F']['2028Y0010']['baseValue'], '400')
        self.assertEqual(values[9], Decimal(320))
        self.assertEqual(sum(values), 1200)
        self.assertIsNone(rows[9]['value'])
        history = next(g for g in historical_actuals(artifact) if g['scenario'] == 'FORECAST')
        self.assertEqual(history['columns'][0][-1], [400, 100, 100])
        self.assertIn('全年预计', history_markdown(history))
        run = artifact['pythonRuns'][0]
        table = artifact['derivedValues'][0]
        replacement = receipt('2028Y0010', 'BUDGET', 999)
        with self.assertRaisesRegex(AnalysisError, '另一情景'):
            verify_allocation(run['allocation'], window, [*run['inputRecords'], replacement],
                              [{**table, 'inputRefs':[*table['inputRefs'], replacement['ref']]}])
        with self.assertRaises(AnalysisError):
            calculate(window, [annual, *rows[:10], receipt('2028Y0011', 'FORECAST', None), rows[-1]])
        with self.assertRaises(AnalysisError):
            calculate(window, [{**annual, 'periodAggregation':{}}, *rows])
        _, direct, _ = calculate(window, [*rows[:9], receipt('2028Y0010', 'FORECAST', 400), *rows[10:]])
        self.assertNotIn('forecastBalances', direct)

    def test_mixed_history_does_not_change_quota_scenario_and_revisions_keep_precision(self):
        question = '按历史预计拆分预算，用2029年预计额度时按整元列示。'
        intent = {'referencePeriods':[segment(2028, '预计')], 'quotaYear':'2029',
                  'plans':[{'id':'p', 'method':'HISTORY_SHARE'}], 'annualScenario':'预计'}
        calendar = source_calendar(intent)
        with self.assertRaises(AnalysisError):
            task_allocation_window('编制2029年预算，按历史预计分月', None, None, None, intent=intent, calendar_receipts=calendar)
        quoted = task_allocation_window(question, None, None, None, intent=intent, calendar_receipts=calendar)
        self.assertEqual(quoted['annualScenario'], 'FORECAST')
        intent['annualSourceText'] = '用2029年预计额度'
        first = task_allocation_window(question, None, None, None, intent=intent, calendar_receipts=calendar)
        self.assertEqual(first['annualScenario'], 'FORECAST')
        follow = dict(intent)
        follow.pop('annualScenario')
        follow.pop('annualSourceText')
        revision = task_allocation_window('同一额度改个分法', None, None, first, intent=follow, calendar_receipts=calendar)
        self.assertEqual(revision['requestedPlaces'], 0)
        changed = task_allocation_window('改成保留一位小数', None, None, first, intent=follow, calendar_receipts=calendar)
        self.assertEqual(changed['requestedPlaces'], 1)
        fresh = task_allocation_window('另一份计划', None, None, None, intent=follow, calendar_receipts=calendar)
        self.assertNotIn('requestedPlaces', fresh)

    def test_two_years_one_quote_and_legacy_abbreviated_dates(self):
        quote = '2025、2026年'
        intent = {'plans': [{'id': 'p', 'method': 'HISTORY_SHARE'}],
                  'referencePeriods': [{**segment(y, '实际'), 'periodText': quote} for y in (2025, 2026)]}
        intent['quotaYear'] = '2027'
        question = f'按{quote}实际把年度预算分到各月'
        result = task_allocation_window(question, None, None, None, intent=intent, calendar_receipts=source_calendar(intent))
        self.assertEqual(len(result['periods']), 24)
        self.assertEqual(declared_months(quote, question)['periods'], result['periods'])
        self.assertEqual(requested_allocation_history(question)['periods'], result['periods'])
        # The quoted fragment is evidence for both years, but each native peer has a distinct date.
        state = {'allocationHistory': {**result, 'quotaYear': '2027'}, 'request': question, 'mode': 'ANALYSIS'}
        query = {'intentDraft': {'targets': [{'id': 'fee'}]}, 'scope': {'periodRequest': {'kind': 'PERIOD',
                 'start': {'type': 'YEAR', 'year': 2027}}}}
        peers = allocation_period_batch(state, query)['peers']
        self.assertEqual(len(peers), 2)
        self.assertIn('2025', peers[0]['periodText'])
        self.assertNotIn('2026', peers[0]['periodText'])
        self.assertIn('2026', peers[1]['periodText'])
        self.assertNotIn('2025', peers[1]['periodText'])

    def test_signed_mixed_history_flows_through_calculation_review_and_visible_grids(self):
        window = declare([segment(2028, '实际数', 1, 10), segment(2028, '预计数', 11, 12)])
        amounts = [120, -20] + [10] * 10
        rows = [receipt(p, scene, amount) for (p, scene), amount in zip(window['periodScenarios'].items(), amounts)]
        rows += [receipt('2028Y0011', 'ACTUAL', 99999), receipt('2028Y0003', 'FORECAST', 88888)]
        artifact, proof, values = calculate(window, rows)
        self.assertEqual(values[:3], [720, -120, 60])
        self.assertEqual(sum(values), 1200)
        self.assertTrue(verified_plan(artifact, window))
        self.assertEqual(frozen_history_window(proof)['periodScenarios'], window['periodScenarios'])
        self.assertFalse(verified_plan(artifact, declare([segment(2028, '实际')])))
        grids = historical_actuals(artifact)
        self.assertEqual([(g['scenario'], len(g['periods'])) for g in grids], [('ACTUAL', 10), ('FORECAST', 2)])
        self.assertIn('逐月预计数', history_markdown(grids[1]))
        self.assertEqual(grids[1]['columns'][0][2], [10, 10])
        self.assertEqual(proof['historyBasis']['F'], 'SOURCE_SHARES')

    def test_wrong_scenario_and_missing_receipt_do_not_count_as_empty(self):
        window = declare([segment(2028, 'FORECAST')])
        rows = [receipt(p, 'FORECAST', 0) for p in window['periods']]
        rows[-1] = receipt(window['periods'][-1], 'ACTUAL', 999)
        with self.assertRaises(AnalysisError) as error:
            calculate(window, rows)
        self.assertIn(window['periods'][-1], error.exception.details['missingPeriods'])
        for value, expected in [(0, 'ALL_ZERO'), (None, 'NO_DATA')]:
            with self.subTest(value=value):
                artifact, proof, values = calculate(window, [receipt(p, 'FORECAST', value) for p in window['periods']])
                self.assertEqual(proof['historyBasis']['F'], expected)
                self.assertEqual(values, [100] * 12)
                self.assertIn('AI 建议', estimate_notes(proof)[0])
                self.assertNotIn('实际', estimate_notes(proof)[0])
                self.assertTrue(verified_plan(artifact, window))

    def test_fixed_rules_and_equal_months_need_only_annual_quota(self):
        for fields, rules, expected in [({'equalMonths': True}, [], [100] * 12),
                                       ({}, [{'member': 'F', 'weights': [0, 0, 1] * 4}], [0, 0, 300] * 4)]:
            with self.subTest(fields=fields):
                window = declare([], 'GUIDED', **fields)
                artifact, _, values = calculate(window, [], rules=rules)
                self.assertEqual(values, expected)
                self.assertTrue(verified_plan(artifact, window))
                self.assertEqual(historical_actuals(artifact), [])
        with self.assertRaises(AnalysisError):
            declare([])
        with self.assertRaises(AnalysisError):
            calculate(declare([], 'GUIDED'), [])

    def test_net_zero_is_not_empty_and_negative_source_totals_are_valid(self):
        window = declare([segment(2028, 'ACTUAL')])
        raw = [50, -50] + [0] * 10
        with self.assertRaisesRegex(AnalysisError, '净额为零'):
            calculate(window, [receipt(p, 'ACTUAL', v) for p, v in zip(window['periods'], raw)])
        _, _, amounts = calculate(window, [receipt(p, 'ACTUAL', -5) for p in window['periods']])
        self.assertEqual(amounts, [100] * 12)
        with self.assertRaises(ValueError):
            allocate_periods(100, {'a': -1, 'b': 2})
        self.assertEqual(sum(allocate_periods(-101, {'a': 4, 'b': -1, 'c': 3}, places=0, signed_weights=True).values()), -101)
        with self.assertRaisesRegex(ValueError, '净额为零'):
            historical_month_weights({'2028Y0001': 20, '2028Y0002': -20}, ['2029Y0001', '2029Y0002'], combination='YEAR_SHARES')

    def test_recovery_queries_keep_each_segments_scenario(self):
        w = declare([segment(2028, 'ACTUAL', 1, 9), segment(2028, 'FORECAST', 10, 12)])
        calls = named_plan_requests('按2028年的数据编制2029年巡检费预算', w, {'metric': '巡检费'})
        self.assertEqual(len(calls), 3)
        self.assertEqual([c['scope']['periodRequest']['start']['period'] for c in calls[1:]], [1, 10])
        self.assertEqual([c['intentDraft']['sharedConditions'][0]['text'] for c in calls[1:]], ['ACTUAL', 'FORECAST'])

    def test_overlapping_scenarios_require_an_explicit_choice(self):
        with self.assertRaisesRegex(AnalysisError, '两种参考情景'):
            declare([segment(2028, 'ACTUAL', 1, 10), segment(2028, 'FORECAST', 10, 12)])
        self.assertEqual(len(declare([segment(2028, '实际'), segment(2028, 'ACTUAL')])['periods']), 12)

    def test_visible_history_is_identified_by_values_or_source_binding(self):
        grid = {'periods': ['2028Y0001'], 'columns': [('巡检费', '元', [Decimal(30)])],
                'planRef': 'plan', 'cellRefs': {('巡检费', '2028Y0001'): 'evidence'}}
        def table(title, cell):
            return f'<h3>{title}</h3><table><tr><th>月份</th><th>巡检费</th></tr><tr><td>1月</td><td>{cell}</td></tr></table>'
        self.assertEqual(missing_history_tables([grid], table('2028年账载支出', '30')), [])
        self.assertEqual(missing_history_tables([grid], table('为预算编制准备的2028年账载支出', '30')), [])
        with self.assertRaisesRegex(AnalysisError, '300'):
            missing_history_tables([grid], table('2028年账载支出', '300'))
        self.assertTrue(missing_history_tables([grid], table('2028年预计数', '30')))
        bindings = [{'key': 'amount', 'field':'value', 'valueRef':'evidence'}]
        self.assertEqual(missing_history_tables([grid], table('发生明细', '{{amount}}'), bindings=bindings), [])
        with self.assertRaisesRegex(AnalysisError, '来源情景'):
            missing_history_tables([grid], table('2028年预计数', '{{amount}}'), bindings=bindings)
        self.assertTrue(missing_history_tables([grid], table('发生明细', '{{other}}'), bindings=bindings))
        self.assertTrue(missing_history_tables([grid, {**grid, 'scenario': 'FORECAST'}], table('2028年汇总', '30')))

    def test_prior_comparison_uses_selected_delivery_and_supports_subsets(self):
        selections = [{'captureRef': f'cap{i}'} for i in range(12)]
        views = {f's{i}': {'selection': sel} for i, sel in enumerate(selections)}
        store = Mock()
        store.get_source_view.side_effect = lambda owner, ref: views[ref]
        def context(key, chosen):
            return {'contextRef': key, 'kind': 'DELIVERED', 'subjectScope': {'basis':'DELIVERED_BUSINESS_TABLES','selections':chosen}}
        turn = SimpleNamespace(state={'request': '把上面那组换个时期', 'businessContexts':[context('first', selections), context('last', selections[:1])]},
                               service=SimpleNamespace(store=store, owner='user'))
        items = [{'membersRef': ref} for ref in views]
        self.assertEqual(_check_prior_item_coverage(turn, items, {'contextRef':'first', 'includePreviousValues':True}), list(views))
        with self.assertRaises(AnalysisError):
            _check_prior_item_coverage(turn, items[:-1], {'contextRef':'first'})
        _check_prior_item_coverage(turn, items[1:3], {'contextRef':'first', 'sourceRefs':['s1', 's2']})
        with self.assertRaises(AnalysisError):
            _check_prior_item_coverage(turn, items[1:3], {'contextRef':'last', 'sourceRefs':['s1']})

    def test_selected_baseline_restores_its_scenario_even_if_period_names_match(self):
        active = declare([segment(2028, 'FORECAST')])
        previous = declare([segment(2028, 'ACTUAL')])
        self.assertEqual(active['quote'], previous['quote'])
        window = {**active, 'comparisonHistoryWindow': previous}
        self.assertEqual(allocation_operand_window({}, {'method': 'HISTORY_SHARE'}, [], window)['periodScenarios'],
                         active['periodScenarios'])
        spec = {'method': 'HISTORY_SHARE', 'referenceBasis': 'PREVIOUS'}
        self.assertEqual(allocation_operand_window({}, spec, [], window)['periodScenarios'], previous['periodScenarios'])
        with self.assertRaisesRegex(AnalysisError, '选择'):
            allocation_operand_window({}, spec, [], active)
        self.assertEqual(plan_for_reference({'annualPeriod':'2029N0001', 'historyPeriod':'以前', 'historyScenario':'ACTUAL'},
                                            '', structured=True), {'annualPeriod':'2029N0001'})

    def test_public_tools_accept_structured_sources_and_optional_member_quotes(self):
        from analysis_extension.tools import AnalysisPython, AnalysisTask
        props = AnalysisTask.input_schema['properties']
        intent = props['allocationIntent']
        refs = intent['properties']['referencePeriods']
        self.assertEqual(set(refs['items']['required']), {'scenario','periodRequest'})
        self.assertEqual(refs.get('minItems', 0), 0)
        self.assertEqual(set(intent['properties']['plans']['items']['required']), {'id', 'method'})
        self.assertNotIn('componentQuote', intent['required'])
        self.assertIn('priorScope', props['comparison']['properties'])
        monthly = AnalysisPython.input_schema['properties']['monthlyPlan']
        self.assertNotIn('historyScenario', monthly['required'])
        self.assertIn('PREVIOUS', monthly['properties']['referenceBasis']['enum'])

    def test_relative_history_uses_its_business_anchor_independently_of_plan_year(self):
        segment = {'scenario': 'ACTUAL', 'periodRequest': {'kind': 'PERIOD', 'start': {'type': 'YEAR', 'yearOffset': -1}}}
        with self.assertRaises(AnalysisError):
            declare([segment])
        window = declare([{**segment, 'anchorYear': 2026}])
        self.assertEqual(window['periods'][0], '2025Y0001')
        self.assertEqual(window['periods'][-1], '2025Y0012')
        self.assertEqual(window['quotaYear'], '2029')

    def test_material_read_and_custom_scene_follow_the_selected_month(self):
        w = declare([segment(2028, 'ACTUAL', 1, 9), segment(2028, '内部测算', 10, 12)])
        state = {'allocationHistory':w, 'mode':'REPORT', 'request':'把2029年的预算按2028年已结账的实际和后续的内部测算拆分',
                 'queryIntent':{'metric':'巡检费'}}
        query = {'scope': {'periodRequest':{'kind':'PERIOD', 'start':{'type':'MONTH','year':2028,'period':11}}},
                 'intentDraft': {'targets':[{'id':'fee','businessPhrases':[{'text':'巡检费'}]}],
                                 'sharedConditions':[{'text':'内部测算'}]}}
        peers = allocation_period_batch(state, query)['peers']
        self.assertEqual({peer['scenario'] for peer in peers}, {'实际', '预算'})
        for peer in peers:
            self.assertIn(peer['periodText'], state['request'])
        implicit = {**state, 'request':'采用结账后的内部测算'}
        self.assertIsNone(allocation_period_batch(implicit, query))
        bind_allocation_scenario(state, query)
        self.assertEqual(query['intentDraft']['targets'][0]['businessPhrases'], [{'text':'巡检费'}])
        draft = {'targets':[{'id':'a'}, {'id':'b'}], 'dimensionScopes': [
            {'targetIds':['b'],'dimensionHint':'本期情景','sourceText':'审定预测','selector':{'type':'VALUES','members':['F_REVISED']}}]}
        self.assertEqual(declared_scenario_targets(draft,'改按审定预测',['F_REVISED']), {'b'})
        self.assertEqual(declared_scenario_targets(draft,'改按审定预测',[]), set())

    def test_full_year_and_monthly_presentation_keep_quota_and_monthly_source_separate(self):
        question = '按2028 年全年逐月实际，分配2029 年年度预算。'
        part = {**segment(2028, '实际'), 'periodText':'2028年全年逐月'}
        intent = {'quotaYear':'2029', 'referencePeriods':[part], 'plans':[{'id':'p','method':'HISTORY_SHARE'}]}
        window = task_allocation_window(question, None, None, None, intent=intent, calendar_receipts=source_calendar(intent))
        state = {'allocationHistory':window, 'mode':'ANALYSIS', 'request':question}
        annual = {'scope':{'periodRequest':annual_request(2029)}, 'intentDraft':{'targets':[{'id':'fee'}]}}
        self.assertEqual(allocation_period_batch(state, annual)['peers'][0]['periodText'], '2028 年全年')
        monthly = {'scope':{'periodRequest':part['periodRequest']}, 'intentDraft':{'targets':[{'id':'fee','periodText':part['periodText']}]}}
        bind_allocation_scenario(state, monthly)
        self.assertEqual(monthly['intentDraft']['targets'][0]['periodText'], '2028 年全年')
        self.assertEqual(monthly['scope']['periodRequest'], segment(2028, '实际')['periodRequest'])
        from analysis_extension.query_comparison import _calendar_caption
        short = window['periods'][:-1]
        self.assertEqual(_calendar_caption(part['periodText'], '实际', question, short), part['periodText'])
        for full in ('2028 年全年实际支出', '2028 年全年的内部测算节奏'):
            scene = '实际' if '实际' in full else '内部测算'
            self.assertEqual(_calendar_caption(full, scene, full, window['periods']), '2028 年全年')
        for named in ('2028年全年巡检费','2028年全年实际中的3月','2028年全年实际的下季度'):
            self.assertEqual(_calendar_caption(named, '实际', named, window['periods']), named)

    def test_material_query_keeps_scenario_out_of_period_quote(self):
        statement = '将2029 年预算按2028 年 1 至 9 月实际和10 至 12 月预计分到各月'
        parts = [{**segment(2028, 'ACTUAL', 1, 9), 'periodText':'2028 年 1 至 9 月实际'},
                 {**segment(2028, 'FORECAST', 10, 12), 'periodText':'10 至 12 月预计'}]
        intent = {'plans':[{'id':'p','method':'HISTORY_SHARE'}], 'referencePeriods':parts, 'quotaYear':'2029'}
        window = task_allocation_window(statement, None, None, None, intent=intent, calendar_receipts=source_calendar(intent))
        state = {'allocationHistory':window, 'mode':'ANALYSIS', 'request':statement}
        lookup = {'scope':{'periodRequest':{'kind':'PERIOD','start':{'type':'YEAR','year':2029,'period':1}}},
                  'intentDraft':{'targets':[{'id':'expense','businessPhrases':[{'text':'费用'}]}]}}
        peers = allocation_period_batch(state, lookup)['peers']
        self.assertEqual([(p['periodText'],p['scenario']) for p in peers],
                         [('2028 年 1 至 9 月','实际'),('10 至 12 月','预计')])
        bind_allocation_scenario(state, lookup)
        self.assertIn('12月', lookup['intentDraft']['presentation']['allocationMonths'])
        self.assertIn({'text':'预算'}, lookup['intentDraft']['targets'][0]['businessPhrases'])
        history_lookup = {'intentDraft': {'targets': [{'id':'fee', 'periodText':'2028年1月至9月'}]},
                          'scope': {'periodRequest':parts[0]['periodRequest']}}
        bind_allocation_scenario(state, history_lookup)
        self.assertEqual(history_lookup['intentDraft']['targets'][0]['periodText'], '2028 年 1 至 9 月')
        history_lookup['intentDraft']['targets'][0]['periodText'] = '2028年10月'
        bind_allocation_scenario(state, history_lookup)
        self.assertEqual(history_lookup['intentDraft']['targets'][0]['periodText'], '2028年10月')
        lookup['scope']['periodRequest']['start']['period'] = 2
        self.assertIsNone(allocation_period_batch(state, lookup))

    def test_selected_context_members_and_form_components_do_not_need_repeated_quotes(self):
        intent = {'plans':[{'id':'p','method':'GUIDED','equalMonths':True}], 'referencePeriods':[],
                  'scope':'SELECTED_MEMBERS', 'members':['服务甲']}
        old = task_allocation_window('把上次选的分项平摊', None, None, None, intent=intent, prior_members=['服务甲'])
        self.assertEqual(old['requestedMembers'], ['服务甲'])
        current = task_allocation_window('按表内费用明细平摊', None, None, None,
                    intent={**intent,'scope':'FORM_COMPONENTS','componentQuotas':True,'members':[]}, metric='综合费用')
        self.assertEqual(current['componentRoot'], '综合费用')
        named = '把综合费用的年度额度按十二个月的实际占比拆开'
        split = {**intent, 'scope':'FORM_COMPONENTS','componentQuotas':True,'members':[]}
        with self.assertRaisesRegex(AnalysisError, 'componentQuote'):
            task_allocation_window(named, None, None, None, intent=split, metric='综合费用')
        quoted = '用每项各自的额度'
        self.assertEqual(task_allocation_window(named + '，' + quoted, None, None, None,
            intent={**split,'componentQuote':quoted}, metric='综合费用')['componentRoot'], '综合费用')
        with self.assertRaises(AnalysisError):
            task_allocation_window('把选定分项平摊', None, None, None, intent=intent, prior_members=['服务乙'])

    def test_native_numeric_types_and_optional_adapter_configuration(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from analysis_extension.activation import load_config
        from analysis_extension.grid_contract import budget_numeric_text
        self.assertEqual(budget_numeric_text('2,000.25', value_type='DECIMAL_STRING'), '2000.25')
        self.assertEqual(budget_numeric_text('2,000.25', value_type='STRING'), '2,000.25')
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'separate-analysis.json'
            cfg = {'schemaVersion':1, 'sources':[{'resourceId':'fixture-resource','toolName':'read_example',
                                                 'adapter':'json-records', 'options':{}}]}
            path.write_text(json.dumps(cfg), encoding='utf-8')
            self.assertEqual(load_config(path)['sources'], cfg['sources'])



class AllocationContractSimulations(PresentationCase):
    def test_revising_a_selected_monthly_plan_keeps_only_the_same_quotas_explicit_precision(self):
        from unittest.mock import patch
        history = declare([segment(2028, '实际')])
        history['requestedPlaces'] = 0
        report, _, _ = calculate(history, [receipt(p, 'ACTUAL', 100) for p in history['periods']])
        report['publicationState'] = 'PUBLISHED'
        context = {'contextRef':'prior', 'analysisRef':'prior:1', 'status':'READY', 'intent':{}, 'subjectScope':{}}
        for year, request, expected in [('2029', '这项巡检费换种拆法', 0),
                                        ('2029', '这项巡检费改为保留一位小数', 1),
                                        ('2030', '用这项巡检费编另一年的额度', None)]:
            with self.subTest(year=year, request=request):
                intent = {'scope':'SELECTED_MEMBERS', 'members':['巡检费'], 'quotaYear':year,
                          'referencePeriods':[segment(2028, '实际')], 'plans':[{'id':'new','method':'GUIDED'}]}
                state = {'turnKey':'revision', 'request':request, 'businessContexts':[context],
                         'selectedContextRefs':['prior'], 'allocationCalendar':source_calendar(intent)}
                turn = self.service.turn = TurnCompletion(self.service, state)
                with patch.object(self.service.store, 'get_analysis', return_value=report):
                    turn.task(mode='ANALYSIS', goal=request, allocationIntent=intent,
                              context={'mode':'CONTINUE','contextRefs':['prior']})
                self.assertEqual(state['allocationHistory'].get('requestedPlaces'), expected)

    async def test_publication_reports_a_precision_mismatch_only_for_an_otherwise_verified_plan(self):
        from unittest.mock import patch
        window = declare([segment(2028, '实际')])
        rows = [receipt(period, 'ACTUAL', i + 1) for i, period in enumerate(window['periods'])]
        report, _, _ = calculate(window, rows, places=2)
        self.service.turn = TurnCompletion(self.service, {'turnKey':'show-precision', 'request':'沿用原版编制口径'})
        self.service.turn.state['allocationHistory'] = {**window, 'requestedPlaces':0}
        with patch.object(self.service.store, 'get_analysis', return_value=report):
            with self.assertRaises(AnalysisError) as caught:
                await self.service.publish(analysisRef='stored:1', requestKey='publish-precision', previewOnly=True)
        self.assertEqual(caught.exception.details['requiredInput'], 'MONTHLY_PRECISION')
        self.assertEqual(caught.exception.details['requestedPlaces'], 0)
        self.assertFalse(caught.exception.details['requiresSourceQuery'])

    async def test_task_uses_the_source_calendar_and_checks_the_published_months(self):
        question = '按上一年一季度实绩分配新年度额度，保留业务日历内的月份。'
        turn = TurnCompletion(self.service, {'turnKey': 'irregular', 'request': question})
        self.service.turn = turn
        source = {'kind': 'PERIOD', 'start': {'type': 'QUARTER', 'year': 2028, 'period': 1}}
        target = annual_request('2029')
        def calendar(turn, requests):
            self.assertEqual(requests, [source, target])
            return 'capture-months', {'action': 'resolvePeriods', 'status': 'SUCCEEDED', 'periodResolutions': [
                {'periodCodes': codes, 'resolutionId': key, 'ruleVersion': 'rev-17', 'taskPeriodType': 'Y'}
                for key, codes in [('history', ['2028Y0001','2028Y0003']), ('target', ['2029Y0001','2029Y0003'])]]}
        self.service.calendar_reader = AsyncMock(side_effect=calendar)
        intent = {'referencePeriods':[{'periodRequest':source, 'scenario':'ACTUAL'}], 'quotaYear':'2029',
                  'plans':[{'id':'p','method':'HISTORY_SHARE'}], 'nonnegativeMonths': True}
        await self.service.task(mode='ANALYSIS', goal=question, allocationIntent=intent)
        await self.service.task(mode='ANALYSIS', goal=question, allocationIntent=intent)
        self.service.calendar_reader.assert_awaited_once()
        window = turn.state['allocationHistory']
        self.assertEqual(window['periods'], ['2028Y0001','2028Y0003'])
        rows = [receipt('2028Y0001','ACTUAL',10),receipt('2028Y0002','ACTUAL',9999),receipt('2028Y0003','ACTUAL',30)]
        artifact, proof, amounts = calculate(window, rows)
        self.assertEqual(amounts, [300, 900])
        self.assertEqual(proof['targetPeriods']['F'], ['2029Y0001','2029Y0003'])
        self.assertEqual(proof['calendarReceipts'][digest(source)]['captureRef'], 'capture-months')
        self.assertTrue(verified_plan(artifact, window))
        self.assertEqual(frozen_history_window(proof)['calendarReceipts'], window['calendarReceipts'])

    async def test_failed_or_missing_calendar_cannot_be_replaced_with_twelve_local_months(self):
        state = {'turnKey':'calendar','request':'按上年实绩分月'}
        self.service.turn = turn = TurnCompletion(self.service, state)
        request = annual_request(2028)
        for callback, expected in ((None, 'ALLOCATION_CALENDAR_REQUIRED'),
                (AsyncMock(return_value=('receipt', {'action':'resolvePeriods','status':'SUCCEEDED','periodResolutions':[]})), 'ALLOCATION_CALENDAR_RECEIPT'),
                (AsyncMock(return_value=('receipt', {'action':'resolvePeriods','status':'SUCCEEDED','periodResolutions':[{
                    'periodCodes':['2028Y0001','2028Y0001'], 'taskPeriodType':'Y','ruleVersion':'v','resolutionId':'r'}]})), 'ALLOCATION_CALENDAR_RECEIPT')):
            self.service.calendar_reader = callback
            with self.assertRaises(AnalysisError) as caught:
                await read_calendar(self.service, turn, [request])
            self.assertEqual(caught.exception.code, expected)
        self.service.calendar_reader = AsyncMock()
        state['executionPolicy'] = {'sourceQueries':False}
        turn.state['executionPolicy'] = state['executionPolicy']
        with self.assertRaises(AnalysisError):
            await read_calendar(self.service, turn, [request])
        self.service.calendar_reader.assert_not_awaited()

    def test_refund_is_valid_history_and_nonnegative_constraint_is_checked_at_delivery(self):
        reference = declare([segment(2028,'实际')])
        rows = [receipt(p,'ACTUAL',v) for p,v in zip(reference['periods'], [120,-20]+[10]*10)]
        artifact, _, amounts = calculate(reference, rows)
        self.assertEqual(sum(amounts),1200)
        self.assertEqual(amounts[1],-120)
        intent = {'plans':reference['plans'], 'referencePeriods':reference['referencePeriods'],
                  'quotaYear':'2029','nonnegativeMonths':True}
        restricted = task_allocation_window('月度预算不能出现负数', None, None, None, intent=intent,
                                            calendar_receipts=source_calendar(intent))
        with self.assertRaises(AnalysisError) as caught:
            calculate(restricted, rows)
        self.assertEqual(caught.exception.code,'ALLOCATION_CONSTRAINT_CONFLICT')
        self.assertEqual(caught.exception.details['period'],'2029Y0002')
        self.assertFalse(verified_plan(artifact,restricted))
        valid, _, amounts = calculate(restricted,[receipt(p,'ACTUAL',10) for p in restricted['periods']])
        self.assertTrue(verified_plan(valid,restricted))
        self.assertEqual(sum(amounts),1200)

    def test_combined_columns_check_each_bound_fact_even_when_the_numbers_match(self):
        period = '2028Y0001'
        def grid(scene, ref):
            return {'periods':[period], 'scenario':scene, 'columns':[('巡检费','元',[Decimal(30)])],
                    'planRef':'plan-'+scene, 'cellRefs':{('巡检费',period):ref}}
        grids = [grid('ACTUAL','observed'), grid('FORECAST','estimated')]
        bindings = [{'key': k, 'valueRef': ref} for k,ref in [('a','observed'),('b','estimated')]]
        def table(left,right,total='30'):
            return ('<h3>2028年巡检费</h3><table><tr><th>月份</th><th>巡检费（实际数）</th><th>巡检费（预计数）</th></tr>'
                    f'<tr><td>1月</td><td>{left}</td><td>{right}</td></tr><tr><td>合计</td><td>{total}</td><td>30</td></tr></table>')
        for html in (table('{{a}}','{{b}}'),table('30','30')):
            self.assertEqual(missing_history_tables(grids,html,bindings=bindings),[])
        with self.assertRaisesRegex(AnalysisError,'来源'):
            missing_history_tables(grids,table('{{b}}','{{a}}'),bindings=bindings)
        with self.assertRaisesRegex(AnalysisError,'300'):
            missing_history_tables(grids,table('{{a}}','{{b}}','300'),bindings=bindings)

    async def test_legacy_period_text_is_confirmed_by_the_same_calendar(self):
        question = '按2025年全年的实际数，把2027年年度预算分到各月。'
        turn = TurnCompletion(self.service, {'turnKey':'legacy-calendar','request':question})
        self.service.turn = turn
        def reply(turn, requests):
            ref, result = calendar_reply(requests)
            for item in result['periodResolutions']:
                item['periodCodes'] = [p for p in item['periodCodes'] if p != '2025Y0002']
            return ref, result
        self.service.calendar_reader = AsyncMock(side_effect=reply)
        result = await self.service.task(mode='ANALYSIS',goal=question,historyPeriod='2025年全年')
        self.assertEqual(result['allocationBasis']['historyMonthCount'],11)
        self.assertNotIn('2025Y0002',turn.state['allocationHistory']['periods'])

    def test_constraint_on_one_plan_does_not_apply_to_its_sibling(self):
        from analysis_extension.allocation_evidence import nonnegative_months
        parts = [segment(2028,'ACTUAL')]
        plans = [{'id':'original','method':'HISTORY_SHARE'}, {'id':'alternative','method':'GUIDED','nonnegativeMonths':True}]
        intent = {'plans':plans,'referencePeriods':parts,'quotaYear':'2029'}
        window = task_allocation_window('参照实际编两版',None,None,None,intent=intent,calendar_receipts=source_calendar(intent))
        self.assertFalse(nonnegative_months(window,'original'))
        self.assertTrue(nonnegative_months(window,'alternative'))
        without_flag = {**intent, 'plans':[plans[0],{'id':'alternative','method':'GUIDED'}]}
        retry = task_allocation_window('参照实际编两版',None,window,None,intent=without_flag,calendar_receipts=source_calendar(intent))
        self.assertTrue(nonnegative_months(retry,'alternative'))
        self.assertFalse(nonnegative_months(retry,'original'))

    def test_calendar_source_uses_bound_connection_among_authorized_tools(self):
        from analysis_extension.allocation_calendar import calendar_origin
        first, second = ({'resourceId': i, 'serverName': 'budget', 'connectionFingerprint': 'v'} for i in ('one','two'))
        turn = SimpleNamespace(state={'queryCaptureRefs':['r']})
        service = SimpleNamespace(store=Mock(), owner='test')
        service.store.get_capture.return_value = {**second, 'sourceAdapter':{'id':'budget-v2'}}
        self.assertEqual(calendar_origin(service,turn,[first,second]),second)
        with self.assertRaises(AnalysisError):
            calendar_origin(service,turn,[first])
        turn.state['queryCaptureRefs'] = []
        with self.assertRaises(AnalysisError) as caught:
            calendar_origin(service,turn,[first,second])
        self.assertEqual(caught.exception.code,'QUERY_SOURCE_SELECTION')

    def test_calendar_metadata_does_not_count_as_a_completed_amount_query(self):
        from analysis_extension.execution_policy import check_query
        turn = TurnCompletion(self.service, {'turnKey':'metadata','request':'仅使用现有材料'})
        request = {'contractVersion':'2.0','action':'resolvePeriods','periodRequests':[annual_request(2028)]}
        origin = {'resourceId':'test','originalToolName':'get_context'}
        capture = self.store.capture(self.service.owner, {**origin, 'toolCallId':'calendar-1', 'request':request,
            'captureState':'success','response':{'state':'success','content':[]}})
        self.assertFalse(turn._add_query_capture(capture))
        self.assertNotIn(capture, turn.state.get('queryCaptureRefs',[]))
        turn.state['executionPolicy'] = {'sourceQueries':False}
        with self.assertRaises(AnalysisError) as caught:
            check_query(turn,origin,request)
        self.assertEqual(caught.exception.code,'EXECUTION_POLICY_BLOCKED')

    def test_generic_sample_binding_is_opt_in_and_adapts_the_real_record_shape(self):
        from pathlib import Path
        import json
        from analysis_extension.activation import load_config
        from analysis_extension.adapters import default_sources
        profile = load_config(Path(__file__).parent/'fixtures/generic-regression-samples/analysis-config.json')
        spec, = profile['sources']
        origin = {'resourceId':spec['resourceId'],'originalToolName':'read_samples'}
        tool = SimpleNamespace(_tool=SimpleNamespace(_tool=SimpleNamespace(meta={}), input_schema={}))
        self.assertIsNone(default_sources().for_tool(tool,origin))
        adapter = default_sources(profile['sources']).for_tool(tool,origin)
        body = {'complete': True,'context':{'batch':'test'},'records':[
            {'id':'f0','label':'样本甲','reference':20,'observed':-2,'period':'业务期甲'}]}
        capture = {**origin,'captureState':'success','response':{'state':'success','content':[{'type':'text','text':json.dumps(body)}]},
                   'captureRef':'fake-input','sourceAdapter':adapter.snapshot()}
        facts = adapter.catalog(capture)
        self.assertEqual({r['measureCode'] for r in facts},{'参考值','观测值'})
        self.assertEqual({str(r['value']) for r in facts},{'20','-2'})

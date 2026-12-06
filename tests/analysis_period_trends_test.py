"""Period charts are anchored to observed budget records and existing calculations."""
import json
import re
from unittest import TestCase

from analysis_extension.document_checks import require_publication_checks
from analysis_extension.document_coverage import reference
from analysis_extension.free_document import compile_document
from analysis_extension.models import AnalysisError
from analysis_extension.period_trends import choices, default_trend, period_code, selected_trends, trend_catalog


def observation(p, value, org='甲', **kwargs):
    row = {'factId': org + p, 'period': '2026N0001', 'executionPeriod': '2026N0001',
           'dimensions': {'DATATIME': p, 'MD_ORG': org, 'MD_SCENE': 'BUDGET'}, 'sourceMeasureCode': 'M',
           'recordTable': 'T', 'headers': ['收入'], 'unit': '元', 'value': value,
           'valueState': 'NO_VALUE' if value is None else 'PRESENT'}
    return {**row, **kwargs}


def artifact(*facts, derived=()):
    return {'facts': list(facts), 'derivedValues': list(derived)}


class PartialBudgetPeriodTests(TestCase):
    def test_an_unread_period_in_another_form_preserves_the_selected_forms_complete_months(self):
        from copy import deepcopy
        from analysis_extension.query_empty_result import completed_result_set
        january, february = '2025Y0001', '2025Y0002'
        rows = [{'factId':p, 'dimensions':{'DATATIME':p}, 'dataPeriod':p, 'measureCode':'M', 'valueState':'PRESENT',
                 'valueType':'DECIMAL_STRING', 'value':'2', 'unit':'元', 'originRefs':['source-'+p]} for p in (january, february)]
        groups = [{'period':p, 'dimensions':{'DATATIME':p}, 'measureCode':'M', 'sourceFactIds':[p], 'sourcePeriods':[p],
                   'missingPeriods':[], 'method':'NATIVE', 'value':'2', 'unit':'元', 'coverage':'COMPLETE'} for p in (january,february)]
        target = {'taskCode':'T', 'formCode':'A', 'formBindingKey':'BUDTASK/T|BUDVIEW/A'}
        result = {'resultSetId':'a', 'context':{'target':target, 'dataPeriodSelection':{'requestedGrain':'Y',
                  'requestedPeriods':[january,february], 'periodGroups':groups}}, 'rows':rows}
        other = deepcopy(result)
        other.update(resultSetId='b', rows=[])
        other['context']['target'] = {**target,'formCode':'B','formBindingKey':'BUDTASK/T|BUDVIEW/B'}
        issue = {'code':'PERIOD_GROUP_INCOMPLETE','taskCode':'T','formCode':'B'}
        receipt = {'status':'PARTIAL','data':{'resultType':'BUDGET_QUERY_RESULT','resultSets':[result,other],'unresolvedGroups':[issue]}}
        self.assertTrue(completed_result_set(receipt, result))
        self.assertFalse(completed_result_set(receipt, other))
        issue.pop('taskCode')
        self.assertFalse(completed_result_set(receipt, result))
        issue['taskCode'] = 'T'
        groups.pop()
        self.assertFalse(completed_result_set(receipt, result))

    def test_available_subtotal_requires_the_same_calendar_gap_in_the_source_receipt(self):
        from copy import deepcopy
        from analysis_extension.budget_period_selection import verified_partial_periods
        group = {'period':'2024J0004','dimensions':{'DATATIME':'2024J0004'},'measureCode':'amount',
                 'sourceFactIds':['oct','nov'],'missingPeriods':['2024Y0012'],'method':'SUM',
                 'value':'7','unit':'元','coverage':'PARTIAL','ruleSource':'form/rule'}
        rows = [{'factId':ref,'dimensions':{'DATATIME':period},'dataPeriod':period,'valueState':'PRESENT',
                 'value':amount,'unit':'元','measureCode':'amount','valueType':'DECIMAL_STRING'}
                for ref,period,amount in [('oct','2024Y0010','3'),('nov','2024Y0011','4')]]
        result = {'rows':rows,'context':{'dataPeriodSelection':{'requestedGrain':'J',
                  'requestedPeriods':['2024J0004'],'periodGroups':[group]}}}
        issue = {'code':'PERIOD_GROUP_INCOMPLETE','diagnostics':deepcopy(group)}
        receipt = {'status':'PARTIAL','data':{'resultSets':[result],'unresolvedGroups':[issue]}}
        self.assertTrue(verified_partial_periods(receipt))
        issue['diagnostics']['missingPeriods'] = ['2024Y0011']
        self.assertFalse(verified_partial_periods(receipt))
        issue['code'] = 'SOURCE_UNAVAILABLE'
        self.assertFalse(verified_partial_periods(receipt))

    def test_confirmed_empty_is_a_completed_read_for_new_and_saved_quarterly_receipts(self):
        from copy import deepcopy
        from analysis_extension.budget_period_selection import checked_period_groups, verified_partial_periods
        from analysis_extension.business_tables import state_markdown
        period = '2026J0004'
        oct, nov, dec = ('2026Y0010', '2026Y0011', '2026Y0012')
        rows = [{'factId': p, 'dataPeriod': p, 'dimensions': {'DATATIME': p}, 'measureCode': 'M',
                 'valueState': 'NO_DATA' if v is None else 'PRESENT', 'unit': '元', 'valueType': 'DECIMAL_STRING', 'value': v}
                for p, v in ((oct, '8230'), (nov, '7980'), (dec, None))]
        group = {'period':period,'dimensions':{'DATATIME':period},'measureCode':'M','sourceFactIds':[oct,nov,dec],
                 'sourcePeriods':[oct,nov], 'missingPeriods':[dec], 'method':'SUM', 'ruleSource':'budget/form',
                 'value':'16210', 'unit':'元','coverage':'PARTIAL'}
        proof = {'requestedGrain':'J','requestedPeriods':[period],'periodGroups':[group]}
        result = {'rows':rows,'context':{'dataPeriodSelection':proof}}
        receipt = {'status':'PARTIAL','data':{'resultSets':[result],'unresolvedGroups':[
                   {'code':'PERIOD_GROUP_INCOMPLETE','diagnostics':deepcopy(group)}]}}
        self.assertTrue(verified_partial_periods(receipt, require_completed_reads=True))
        self.assertIn('预算查询已完成', state_markdown(receipt))
        self.assertNotIn('未解决事项', state_markdown(receipt))
        rows[-1]['valueState'] = 'NOT_LOADED'
        self.assertFalse(verified_partial_periods(receipt, require_completed_reads=True))
        rows[-1]['valueState'] = 'NULL'
        group.update(coverage='COMPLETE',amountCoverage='SUBTOTAL',noDataPeriods=[dec],unreadPeriods=[])
        assessed = checked_period_groups(result)[0][0]
        self.assertTrue(assessed['requestedReadComplete'])
        self.assertEqual([dec], assessed['noDataPeriods'])
        rows[-1]['valueState'] = 'NOT_LOADED'
        with self.assertRaises(AnalysisError):
            checked_period_groups(result)
        rows.pop()
        group.update(sourceFactIds=[oct,nov],missingPeriods=[],noDataPeriods=[])
        proof['requestedPeriods'] = [oct,nov]
        self.assertTrue(checked_period_groups(result)[0][0]['requestedReadComplete'])


def document(a, ref=None):
    element = f'<div data-analysis-trend="{ref}"></div>' if ref else ''
    return compile_document(a, {'title': '预算分析', 'html': '<html><head></head><body>'+element+'</body></html>'})


def scenario_values(scene, label, months, **fields):
    rows = []
    for period, value in months:
        rows.append(observation(period, value, factId=scene+period, inputRole='REFERENCE' if scene == 'ACTUAL' else 'PRIMARY',
            dimensions={'DATATIME':period, 'MD_SCENE':scene, 'ITEM':'a'},
            dimensionNames={'ITEM':'线路费', 'MD_SCENE':label}, headers=['线路费', period, label],
            context={'sourceId':'source', 'snapshotId':'snapshot'}, bindingRef='bound-form', metricKey='measure', **fields))
    return rows


class PeriodTrendTest(TestCase):
    def test_fully_empty_reference_scene_does_not_hide_the_requested_amount_pair(self):
        months = [('2026Y0001', '10'), ('2026Y0002', '12')]
        base = [*scenario_values('BUDGET', '预算数', months), *scenario_values('ACTUAL', '实际数', months)]
        extra = [dict(f, inputRole='REFERENCE') for f in
                 scenario_values('OTHER', '另一情景', [('2026Y0001', None), ('2026Y0003', None)])]
        charts = trend_catalog(artifact(*base, *extra))
        pair = charts[default_trend(charts)]
        self.assertEqual(pair['periodComparison'], 'BUDGET_ACTUAL')
        self.assertEqual([p['code'] for p in pair['periods']], [m for m, _ in months])
        self.assertEqual([s['label'] for s in pair['series']], ['预算数', '实际数'])
        for change in ({'value': '0', 'valueState': 'PRESENT'}, {'valueState': 'READ_FAILED'},
                       {'inputRole': 'PRIMARY'}):
            with self.subTest(change=change):
                result = trend_catalog(artifact(*base, {**extra[0], **change}, extra[1]))
                self.assertFalse(any(chart.get('periodComparison') for chart in result.values()))

    def test_explicit_display_months_limit_the_pair_and_its_lanes_without_rewriting_prior_charts(self):
        from analysis_extension.period_trends import requested_chart_periods
        periods = requested_chart_periods({'period':'2024年3—4月'}, '比较 2024 年 3—4 月的预算与实际，画逐月图。')
        self.assertEqual(periods, ['2024Y0003', '2024Y0004'])
        self.assertEqual(requested_chart_periods({'period':'2024年3—4月'}, '画 2024 年 3 月至 4 月的对比图。'), periods)
        for q in ('比较2024年3—4月与去年同期', '截至2024年3—4月累计', '2024年3—4月及6月画图'):
            self.assertFalse(requested_chart_periods({'period':'2024年3—4月'}, q))
        rows = [(f'2024Y{n:04}', str(n)) for n in range(2, 6)]
        source = artifact(*scenario_values('BUDGET','预算数',rows),
                          *scenario_values('ACTUAL','实际数',[*rows[:2],(rows[2][0],None),rows[3]]))
        original = trend_catalog(source)
        scoped = trend_catalog({**source, 'chartPeriods': periods})
        ref = default_trend(scoped)
        self.assertNotIn(ref, original)
        self.assertEqual([p['code'] for p in scoped[ref]['periods']], periods)
        self.assertEqual([[p['value'] for p in line['points']] for line in scoped[ref]['series']],
                         [['3','4'],['3',None]])
        self.assertEqual(len(trend_catalog(source)[default_trend(original)]['periods']), 4)
        for requested in (['2024Y0005','2024Y0006'], ['2024Y0006','2024Y0007']):
            self.assertFalse(trend_catalog({**source,'chartPeriods':requested}))

    def test_period_comparison_pairs_by_actual_period_preserves_zero_null_and_sign(self):
        from analysis_extension.period_trend_scenes import scenes_for_views
        budget = scenario_values('BUDGET', '预算数', [('2026Y0004','0'),('2026Y0001','-5'),('2026Y0003','10'),('2026Y0002','0')])
        actual = scenario_values('ACTUAL', '实际数', [('2026Y0005','3'),('2026Y0004','0.00'),('2026Y0002', None),('2026Y0001','-3')])
        a = artifact(*reversed(actual+budget))
        charts = trend_catalog(a)
        ref = default_trend(charts)
        pair = selected_trends(charts, [ref])[ref]
        self.assertEqual(pair['periodComparison'], 'BUDGET_ACTUAL')
        self.assertEqual([s['label'] for s in pair['series']], ['预算数','实际数'])
        self.assertEqual([p['axisLabel'] for p in pair['periods']], ['1月','2月','3月','4月','5月'])
        points = {p['periodIndex']:p for p in pair['series'][1]['points']}
        self.assertTrue(points[0]['aboveBudget'])
        self.assertLess(points[0]['barPosition'], pair['barAxis']['zero'])
        self.assertNotIn('barPosition',points[1])
        self.assertNotIn(2,points)
        self.assertFalse(points[3]['aboveBudget'])
        self.assertEqual(points[3]['barPosition'], pair['barAxis']['zero'])
        self.assertNotIn('aboveBudget',points[4])
        scene, = scenes_for_views(a,[{'trendRef':ref, 'viewId':'values'}])
        self.assertEqual(set(scene['rowKeys']),{r['factId'] for r in actual+budget if r['value'] is not None})
        self.assertEqual([p['rowKey'] for p in scene['primitives'] if p['kind']=='rect' and p['tone']=='negative'], ['ACTUAL2026Y0001'])

    def test_only_unique_counterpart_scope_can_supply_a_grouped_comparison(self):
        months = [('2025J0004','10'),('2026J0001','10')]
        b = scenario_values('B', '预算数', months)
        a = scenario_values('V', '实际值', months)
        for other in ({'unit':'%'}, {'scale':1000}, {'bindingRef':'another'}, {'periodMode':'YEAR_TO_DATE'},
                      {'context':{'sourceId':'source','snapshotId':'other'}}, {'metricKey':'other'},
                      {'formContext':{'hiddenDimensionCodes':['MD_SCENE']}}):
            with self.subTest(change=other):
                self.assertFalse(any(c.get('periodComparison') for c in trend_catalog(artifact(*b,*(dict(row,**other) for row in a))).values()))
        pair = next(c for c in trend_catalog(artifact(*b,*a)).values() if c.get('periodComparison'))
        from analysis_extension.period_trends import plot_geometry
        self.assertEqual([p['axisLabel'] for p in plot_geometry(pair)['periods']],['2025年第4季度','2026年第1季度'])
        for other in (scenario_values('V2','实际数',months), [dict(a[0], factId='conflicting-row')]):
            self.assertFalse(any(c.get('periodComparison') for c in trend_catalog(artifact(*b,*a,*other)).values()))
        self.assertFalse(any(c.get('periodComparison') for c in trend_catalog(artifact(b[0],a[0])).values()))
        nulls = scenario_values('V','实际值',[(p,None) for p,_ in months])
        pair = next(c for c in trend_catalog(artifact(*b,*nulls)).values() if c.get('periodComparison'))
        self.assertTrue(all(p['value'] is None for p in pair['series'][1]['points']))

    def test_markdown_selecting_both_source_trends_places_one_pair(self):
        from analysis_extension.report_markdown import compile_source
        months = [('2026Y0001','1000.50'),('2026Y0002','0')]
        a = artifact(*scenario_values('B','预算数',months), *scenario_values('A','实际数',months))
        charts = trend_catalog(a)
        pair = default_trend(charts)
        self.assertIn('逐期预算与实际对比',choices(charts)[0]['Markdown'])
        for links in ([], list(reversed(charts))):
            md = '## 执行情况\n\n' + '\n\n'.join(f'![时期趋势](charts/{key}.svg)' for key in links)
            html, _, sources = compile_source(a, {'title':'费用', 'markdown':md})
            self.assertEqual(html.count('data-analysis-trend='), 1)
            self.assertEqual(sources,['charts/' + pair + '.svg'])

    def test_raw_report_and_structured_one_sided_placement_also_include_the_pair(self):
        from analysis_extension.period_trend_scenes import scenes_for_views
        periods = [('2026Y0001','0'), ('2026Y0002','0.00')]
        a = artifact(*scenario_values('B','预算数',periods), *scenario_values('A','实际数',periods))
        charts = trend_catalog(a)
        ref = default_trend(charts)
        source_refs = [k for k in charts if k != ref]
        compiled = document(a)
        self.assertEqual(compiled['periodTrendRefs'],[ref])
        compiled = document(a,source_refs[0])
        self.assertCountEqual(compiled['periodTrendRefs'], [source_refs[0],ref])
        scenes = scenes_for_views(a,[{'viewId':'v'+str(i),'trendRef':r} for i,r in enumerate(source_refs)])
        self.assertEqual(len(scenes),1)
        self.assertEqual(len(scenes[0]['rowKeys']),4)
        pair = selected_trends(charts,[ref])[ref]
        self.assertEqual(pair['barAxis'],{'zero':0,'ticks':[{'label':'0','position':0}]})
        self.assertTrue(all(p['aboveBudget'] is False for p in pair['series'][1]['points']))

    def test_mark_higher_actual_using_source_decimals(self):
        b = scenario_values('B', '预算数', [('2026Y0001','9007199254740992.01'),('2026Y0002','1.005')])
        a = scenario_values('A', '实际值', [('2026Y0002','1.004'),('2026Y0001','9007199254740992.02')])
        charts = trend_catalog(artifact(*b,*a))
        ref = default_trend(charts)
        points = selected_trends(charts,[ref])[ref]['series'][1]['points']
        self.assertEqual([p['aboveBudget'] for p in points],[True,False])

    def test_comparable_scenarios_include_reference_values_on_the_same_chart(self):
        from copy import deepcopy
        rows = []
        for role, scene, name in [('PRIMARY', 'R', '实际数'), ('REFERENCE', 'F', '滚动预测')]:
            for index in (1, 2):
                p = f'2026Y000{index}'
                rows.append(observation(p, str(index), inputRole=role, factId=scene+p,
                    dimensions={'DATATIME':p, 'MD_SCENE':scene, 'ITEM':'a'},
                    dimensionNames={'MD_SCENE':name,'ITEM':'线路费'}, headers=['线路费',p,name],
                    context={'sourceId':'source','snapshotId':'snap'}, bindingRef='task/form', metricKey='cell-measure'))
        charts = trend_catalog(artifact(*rows))
        chosen = default_trend(charts)
        self.assertEqual({s['label'] for s in charts[chosen]['series']}, {'实际数','滚动预测'})
        self.assertEqual(document(artifact(*rows),chosen)['valueRefs'], sorted(r['factId'] for r in rows))
        self.assertEqual(default_trend(trend_catalog(artifact(*reversed(rows)))),chosen)
        self.assertIsNone(default_trend({**charts,'calc':{'derivedRef':'computed'}}))
        for alteration in ({'bindingRef':'other'}, {'unit':'%'}, {'metricKey':'other-measure'},
                           {'context':{'sourceId':'source','snapshotId':'other'}}, {'periodMode':'YEAR_TO_DATE'},
                           {'inputPurpose':'FORMULA'}, {'dimensions':{'DATATIME':'2026Y0002','ITEM':'b','MD_SCENE':'F'}}):
            changed = deepcopy(rows)
            changed[-1].update(alteration)
            self.assertTrue(all(len(c['series'])==1 for c in trend_catalog(artifact(*changed)).values()))
        unrelated = [dict(r, factId='other-'+r['factId'], bindingRef='another-form') for r in rows]
        self.assertIsNone(default_trend(trend_catalog(artifact(*rows,*unrelated))))

    def test_actual_quarters_series_refs_exact_order_zero_and_gap(self):
        a = artifact(observation('2026J0003', None), observation('2026J0001', '0'),
                     observation('2026J0004', '-1.005'), observation('2026J0004', '9.01', '乙'),
                     observation('2026J0001', '9.00', '乙'))
        charts = trend_catalog(a)
        key, = charts
        self.assertEqual(key, next(iter(trend_catalog(artifact(*reversed(a['facts']))))))
        doc = document(a, key)
        from jsonschema import Draft202012Validator
        from analysis_extension.protocol import validator
        Draft202012Validator(validator().schema['properties']['freeDocument']).validate(doc)
        data = json.loads(re.search(r'<script id="analysis-host-data".*?>(.*?)</script>', doc['html'])[1])['trends'][key]
        self.assertEqual([p['label'] for p in data['periods']], ['2026年第1季度', '2026年第3季度', '2026年第4季度'])
        self.assertEqual(data['periods'][1]['order'] - data['periods'][0]['order'], 2)
        lines = {line['label']: line['points'] for line in data['series']}
        self.assertEqual([p['value'] for p in lines['甲']], ['0', None, '-1.005'])
        self.assertEqual([p['periodIndex'] for p in lines['乙']], [0,2])
        self.assertEqual(set(doc['valueRefs']), {f['factId'] for f in a['facts']})
        self.assertEqual(reference(doc, {'trendRef': key}), 'bound:["periodTrend","'+key+'"]')

    def test_single_period_many_units_reference_only_and_all_null(self):
        self.assertFalse(trend_catalog(artifact(observation('2026N0001','1'),observation('2026N0001','2','乙'))))
        self.assertFalse(trend_catalog(artifact(observation('2026J0001',None),observation('2026J0002',None))))
        self.assertFalse(trend_catalog(artifact(observation('2026J0001','0'),observation('2026J0002','5',inputRole='REFERENCE'))))
        self.assertFalse(trend_catalog(artifact(observation('2026N0001','2'),observation('2026J0001','2'))))
        openings=[observation(p,'2',dimensions={'MD_ORG':'甲'},period=p,executionPeriod=p)
                  for p in ('2025N0001','2026N0001')]
        self.assertFalse(trend_catalog(artifact(*openings)))
        for row in openings:
            row['dataPeriod'] = row['executionPeriod']
        self.assertEqual(len(trend_catalog(artifact(*openings))),1)

    def test_distinct_table_scope_grain_unit_and_cumulative_basis(self):
        first, second = observation('2026J0001','1'), observation('2026J0002','3')
        for change in ({'unit':'%'},{'recordTable':'T2'},{'bindingRef':'B'}, {'periodMode':'YEAR_TO_DATE'},
                       {'sourceMeasureCode':'M2'}, {'dimensions': {**second['dimensions'],'MD_SCENE':'ACTUAL'}}):
            with self.subTest(change=change):
                self.assertFalse(trend_catalog(artifact(first, {**second, **change})))
        self.assertFalse(trend_catalog(artifact(first, second, {**first, 'factId':'duplicate'})))
        self.assertFalse(trend_catalog(artifact({**first,'headers':['收入','本期']}, {**second,'headers':['收入','累计']})))

    def test_supplemental_formula_operands_do_not_invent_a_temporal_objective(self):
        facts = [observation('2026J000'+p,'9', inputMemberships=[{'inputRole':'PRIMARY','inputPurpose':'FORMULA'}]) for p in ('1','2')]
        self.assertFalse(trend_catalog(artifact(*facts)))
        checks=[{'formulaTrace':{'targetFactRef':f['factId']}} for f in facts]
        self.assertEqual(len(trend_catalog(artifact(*facts, derived=checks))),1)

    def test_structured_chart_preserves_time_gaps_and_uses_shared_scale(self):
        from analysis_extension.period_trend_scenes import scenes_for_views
        from analysis_extension.report import svg
        a=artifact(*[observation('2026J000'+p, v, org) for org in ('甲','乙')
                     for p,v in [('1','0'),('2',None),('3','-2'),('4','9')]])
        key, = trend_catalog(a)
        scenes=scenes_for_views(a, [{'viewId':'results','trendRef':key}])
        self.assertEqual(len(scenes),2)
        for scene in scenes:
            self.assertEqual(scene['viewId'],'results')
            self.assertEqual(sum(m['kind']=='rect' for m in scene['primitives']),3)
            self.assertEqual(sum(m['kind']=='line' for m in scene['primitives']),1)
            self.assertIn('2026年第4季度',svg(scene))

    def test_calculated_quarters_use_exact_named_rows_and_own_units(self):
        rows = [{'rowRef': str(i), 'values':{'quarter':p,'team':'甲','revenue':v}} for i,(p,v) in
                enumerate([('2026年第二季度','10000000000000000000001'),('2026年第一季度','10000000000000000000000')])]
        derived = {'derivedId': 'calc1','outputKind':'TABLE','calculationValidation':'PASS','rows':rows,
                   'columns':[{'name':'quarter','type':'STRING'},{'name':'team','type':'STRING'},
                              {'name':'revenue','type':'DECIMAL_STRING','label':'收入','unit':'元'}]}
        a = artifact(derived=[derived])
        catalog = trend_catalog(a)
        k, = catalog
        self.assertEqual(choices(catalog)[0]['期数'],2)
        result = selected_trends(catalog,[k])[k]
        self.assertEqual([p['height'] for p in result['series'][0]['points']], [0,1])
        self.assertEqual(document(a,k)['valueRefs'],['calc1'])
        self.assertFalse(trend_catalog(artifact(derived=[{**derived,'calculationValidation':'BLOCKED'}])))

    def test_missing_or_wrong_marker_has_local_repair_and_no_opaque_point_list(self):
        a=artifact(observation('2026J0001','1'),observation('2026J0002','3'))
        for key in (None,'invented'):
            with self.assertRaises(AnalysisError) as caught:
                document(a,key)
            self.assertEqual(caught.exception.code,'DOCUMENT_TREND_REQUIRED')
            self.assertFalse(caught.exception.details['requiresBuild'])
            self.assertFalse(caught.exception.details['requiresSourceQuery'])
            self.assertNotIn('points',str(caught.exception.details['trendChoices']))
        doc=document(a,next(iter(trend_catalog(a))))
        sample={'viewport':{'width':900,'height':700},'status':'MEASURED','blocking':False,'orders':[],
                'valueCoverage':{'complete':True,'charted':[],'presented':[]}}
        with self.assertRaises(AnalysisError) as caught:
            require_publication_checks(doc,[sample], 'offline')
        self.assertEqual(caught.exception.code,'DOCUMENT_TREND_COVERAGE_MISSING')

    def test_supported_calendar_labels(self):
        self.assertIsNone(period_code('2025R0366'))
        self.assertEqual(period_code('2026年下半年'),'2026H0002')
        self.assertEqual(period_code('2026年10月'),'2026Y0010')
        self.assertIsNone(period_code('2026J0005'))

    def test_tool_schema_accepts_a_chart_only_and_report_review_gets_a_small_receipt(self):
        from jsonschema import validate
        from types import SimpleNamespace
        from analysis_extension.tools import DOCUMENT
        from analysis_extension.render_evidence import review_text
        a = artifact(observation('2026J0001','0'),observation('2026J0002','9'))
        key, = trend_catalog(a)
        validate({'title':'趋势','html':f'<div data-analysis-trend="{key}"></div>'},DOCUMENT)
        validate({'title':'趋势','path':'trend.html'},DOCUMENT)
        a['freeDocument'] = document(a,key)
        result = review_text(SimpleNamespace(service=SimpleNamespace(store=None)), a, '报告')
        self.assertEqual(result['documentTrends'],[{'metric':'收入','unit':'元','series':1,'from':'2026年第1季度',
                                                  'to':'2026年第2季度','periods':2,'measured':False}])

"""Committed source evidence across grouping follow-ups, failures and explicit changes."""
from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from analysis_extension.conversation_context import save_context, next_context_state, select_context
from analysis_extension.followup_scope import prepare_request
from analysis_extension.language_evidence import bind
from analysis_extension.models import AnalysisError
from analysis_extension.query_attempts import prepare, logical_request


class SourceEvidenceTest(TestCase):
    def test_batch_formula_labels_belong_to_the_value_scenario_even_for_empty_cells(self):
        from analysis_extension.adapters.budget_query import runtime_dimension_names, cell_dimension_names
        coordinate = {'observationId': 'budget-grid', 'cell': '3:4'}
        origins = [{'originId': 'template', 'sourceType': 'FORM_RUNTIME', 'runtime': coordinate},
                   {'originId': 'actual', 'sourceType': 'BATCH_QUERY', 'runtime': coordinate, 'scenarioFallback': {'template': True}}]
        formula = {'templateObservationId': 'budget-grid', 'observationId': 'target-grid', 'valueScenario': 'FORECAST'}
        def row(origin, scene, name):
            return {'valueState': 'EMPTY', 'originRefs': [origin], 'dimensions': {'MD_SCENE': scene, 'MD_ORG': 'A'},
                    'dimensionNames': {'MD_SCENE': name, 'MD_ORG': '上海久其'}}
        result = {'analysis': {'scenarioFormula': formula}, 'rows': [row('actual', 'FORECAST', '预计数'),
                   row('template', 'BUDGET', '预算数'), row('actual', 'ACTUAL', '错误来源')]}
        ix = runtime_dimension_names({'data': {'origins': origins, 'resultSets': [result]}})
        self.assertEqual(cell_dimension_names(ix, 'target-grid', '3:4', {'MD_ORG': 'A','MD_SCENE': 'FORECAST'}),
                         {'MD_ORG': '上海久其','MD_SCENE': '预计数'})
        self.assertEqual(cell_dimension_names(ix, 'budget-grid', '3:4', {'MD_SCENE': 'BUDGET'}), {'MD_SCENE': '预算数'})
        self.assertEqual(cell_dimension_names(ix, 'target-grid', '3:4', {'MD_SCENE': 'ACTUAL'}), {})
        self.assertEqual(cell_dimension_names(ix, 'other-form', '3:4', {'MD_ORG': 'A'}), {})

    def test_composition_query_reuses_independent_subjects_without_splitting_account_names(self):
        from analysis_extension.objectives import prepare_composition_query
        a, b = '通讯费及入网费', '车辆费用'
        q = f'{a}和{b}的全年预计分别由哪些分项组成？请分别给出预计的合计和分项金额。'
        state = {'request': q, 'queryIntent': {'metric': a + '、' + b}, 'objectives': [
            {'capability': 'DATA_COMPOSITION', 'question': s + '全年预计由哪些分项组成'} for s in (a, b)]}
        draft = {'targets': [{'id': 't1', 'businessPhrases': [{'text': a}], 'periodText': '2026年'}],
                 'dimensionScopes': [{'targetIds': ['t1'], 'dimensionHint': '组织机构'}]}
        request = {'intentDraft': deepcopy(draft)}
        self.assertTrue(prepare_composition_query(state, request))
        result = request['intentDraft']
        self.assertEqual([t['businessPhrases'][0]['text'] for t in result['targets']], [a, b])
        self.assertEqual(result['dimensionScopes'][0]['targetIds'], ['t1', 't2'])
        self.assertIn('合计和分项金额', result['presentation']['statistics'])
        self.assertTrue(prepare_composition_query(state, request))
        self.assertEqual(len(result['targets']), 2)
        state['objectives'][1]['question'] = b + '去年实际由哪些分项组成'
        request = {'intentDraft': deepcopy(draft)}
        self.assertFalse(prepare_composition_query(state, request))
        self.assertEqual(request['intentDraft'], draft)
        state['objectives'].pop()
        state['queryIntent']['metric'] = a
        self.assertFalse(prepare_composition_query(state, request))
        self.assertEqual([t['businessPhrases'][0]['text'] for t in request['intentDraft']['targets']], [a])

    def test_runtime_labels_follow_the_selected_member_of_each_dimension(self):
        from analysis_extension.adapters.budget_query import runtime_dimension_names, cell_dimension_names
        rows = [{'dimensions': {'D': code}, 'dimensionNames': {'D': name}, 'originRefs': ['origin']}
                for code, name in [('A', '情景甲'), ('B', '情景乙')]]
        receipt = {'data': {'origins': [{'originId': 'origin', 'sourceType': 'FORM_RUNTIME',
                                        'runtime': {'observationId': 'view', 'cell': '11:5'}}],
                            'resultSets': [{'rows': rows}]}}
        def read(member):
            return cell_dimension_names(runtime_dimension_names(receipt), 'view', '11:5', {'D': member})
        self.assertEqual(read('A'), {'D': '情景甲'})
        self.assertEqual(read('B'), {'D': '情景乙'})
        self.assertEqual(read('anchor'), {})
        rows.append({**rows[0], 'dimensionNames': {'D': '冲突名称'}})
        self.assertEqual(read('B'), {'D': '情景乙'})
        with self.assertRaisesRegex(AnalysisError, '成员 A'):
            read('A')

    def test_bound_single_member_keeps_its_exact_quote(self):
        scope = {'dimensionHint': 'MD_ORG', 'sourceText': '示例集团', 'selector': {'type': 'VALUES', 'members': ['示例集团']}}
        request = {'question': '查示例集团今年的收入', 'intentDraft': {'dimensionScopes': [scope]}}
        self.assertEqual(bind(None, request)['intentDraft']['dimensionScopes'][0]['sourceText'], '示例集团')

    def fixture(self):
        quote = '从利润表查询久其集团二级单位的26年净利润预算，并按从大到小排'
        scope = {'id': 'org', 'dimensionHint': '组织机构', 'sourceText': quote,
                 'selector': {'type': 'HIERARCHY', 'rootText': '久其集团', 'level': 2}}
        record = {'draft': scope, 'appliesToAllTargets': True, 'captureRef': 'previous',
                  'confirmedSource': {'executionId': 'execution', 'scopeId': 'org', 'contextId': 'original-context', 'querySessionId': 'original-session'}}
        capture = {'originalToolName': 'execute_budget_query', 'response': {}, 'request': {
            'question': quote, 'scope': {'formNames': ['利润表'], 'periodCode': '2026N0001'},
            'intentDraft': {'dimensionScopes': [scope], 'sharedConditions': [], 'targets': [
                {'id': 't', 'periodText': '26年', 'businessPhrases': [
                    {'text': '净利润', 'sourceText': '净利润'}, {'text': '预算', 'sourceText': '预算'}]}]}}}
        receipt = {'status': 'SUCCEEDED', 'data': {'resultSets': [{'resolvedTerms': [
            {'term': '净利润', 'dimensionCode': 'MD_BUDACCOUNT'}, {'term': '预算', 'dimensionCode': 'MD_SCENE'}]}]}}
        service = SimpleNamespace(owner='owner', store=SimpleNamespace(get_capture=Mock(return_value=capture)),
            sources=SimpleNamespace(for_capture=Mock(return_value=SimpleNamespace(raw_receipt=Mock(return_value=receipt)))))
        state = {'turnKey': 'group', 'request': '按板块口径分析一下二级单位的数据',
                 'followupContext': {'mode': 'CONTINUE', 'changedFields': ['grouping']},
                 'inheritedScope': {'captureRefs': ['previous'], 'selections': []},
                 'inheritedDimensionScopes': [record],
                 'previousQueryIntent': {'metric': '净利润', 'scenario': '预算', 'period': '26年', 'population': '久其集团二级单位'}}
        request = {'purpose': 'QUERY', 'groupBy': ['板块'], 'intentDraft': {'sharedConditions': [],
                   'targets': [{'id': 't', 'periodText': '26年', 'businessPhrases': [{'text': '净利润'}, {'text': '预算'}]}]}}
        return SimpleNamespace(state=state, service=service), capture, request

    def prepare(self, turn, capture, request):
        with patch('analysis_extension.followup_scope._same_source', return_value=True), patch(
                'analysis_extension.followup_scope._inherited_tables', return_value=[(None, capture, None, None)]):
            return prepare_request(turn, {'originalToolName': 'execute_budget_query'}, request)

    def test_grouping_retains_scope_without_copying_the_historical_form_into_hard_constraints(self):
        turn, capture, request = self.fixture()
        result = self.prepare(turn, capture, request)
        inherited = result['intentDraft']['dimensionScopes'][0]
        self.assertEqual(inherited['sourceText'], capture['request']['question'])
        self.assertEqual(inherited['confirmedSource'], {'executionId': 'execution', 'scopeId': 'org',
                                                      'contextId': 'original-context', 'querySessionId': 'original-session'})
        self.assertNotIn('formNames', result.get('scope', {}))
        for word in ['久其集团', '净利润', '预算', '26年']:
            self.assertIn(word, result['contextText'])
        self.assertNotIn(capture['request']['question'], result['contextText'])
        self.assertEqual(result['question'], turn.state['request'])
        self.assertTrue(any(r['source'] == 'CONFIRMED_EXECUTION' for rows in turn.state['businessEvidence'].values() for r in rows))

    def test_member_reuse_releases_scope_bound_shared_names_including_after_facts(self):
        for dimension, root in [('MD_ORG', '久其集团'), ('MD_PROJECT', '示例项目'), ('CUSTOM_DIM', '示例分类')]:
            for archived in (False, True):
                with self.subTest(dimension=dimension, archived=archived):
                    turn, capture, _ = self.fixture()
                    turn.state['request'] = '按分类分析这些数据'
                    turn.state['previousQueryIntent'].pop('population', None)
                    capture['response'] = {'fixture': 'native-receipt'}
                    prior = capture['request']
                    prior['question'] = root + '26年净利润预算'
                    prior['intentDraft']['sharedConditions'] = [{'text': root, 'sourceText': root}]
                    prior['intentDraft']['dimensionScopes'][0]['selector']['rootText'] = root
                    if dimension == 'CUSTOM_DIM':
                        prior['intentDraft']['dimensionScopes'][0]['selector'] = {
                            'type': 'FILTER', 'where': {'fieldHint': '分类', 'op': 'EQ', 'value': root}}
                    receipt = turn.service.sources.for_capture.return_value.raw_receipt.return_value
                    receipt['data']['resultSets'][0]['targetId'] = 't'
                    receipt['data']['scopeResolution'] = [{'id': 'org', 'status': 'RESOLVED', 'dimCode': dimension}]
                    if archived:
                        receipt['data']['sourceBasis'] = {'operation': 'IMMUTABLE_FACT_VIEW', 'originalRequest': deepcopy(prior)}
                        capture['request'] = {'question': '筛选原值', 'basis': {'kind': 'FACTS'},
                                              'intentDraft': {'targets': [], 'sharedConditions': []}}
                    result = self.prepare(turn, capture, {'purpose': 'QUERY', 'groupBy': ['分类'],
                        'basis': {'kind': 'MEMBERS', 'memberDimensions': [dimension]}})
                    self.assertNotIn(root, result.get('contextText', ''))
                    self.assertEqual(result['intentDraft']['sharedConditions'], [])
                    self.assertEqual([p['text'] for p in result['intentDraft']['targets'][0]['businessPhrases']], ['净利润', '预算'])
                    self.assertFalse(result['intentDraft'].get('dimensionScopes'))

    def test_legacy_member_projection_preserves_the_other_scope_in_the_same_receipt(self):
        turn, capture, _ = self.fixture()
        turn.state['request'] = '按分类分析这些项目'
        turn.state['previousQueryIntent']['population'] = '久其集团'
        capture['response'] = {'fixture': 'native-receipt'}
        draft = capture['request']['intentDraft']
        project = deepcopy(turn.state['inheritedDimensionScopes'][0])
        project['draft'].update(id='project', dimensionHint='项目',
                                selector={'type': 'VALUES', 'members': ['示例项目']})
        project['confirmedSource']['scopeId'] = 'project'
        turn.state['inheritedDimensionScopes'].append(project)
        draft['dimensionScopes'].append(project['draft'])
        capture['request']['question'] += '，范围为示例项目'
        draft['sharedConditions'] = [{'text': s, 'sourceText': s} for s in ('示例项目', '久其集团')]
        receipt = turn.service.sources.for_capture.return_value.raw_receipt.return_value
        receipt['data']['resultSets'][0]['targetId'] = 't'
        receipt['data']['scopeResolution'] = [
            {'id': 'org', 'status': 'RESOLVED', 'dimCode': 'MD_ORG'},
            {'id': 'project', 'status': 'RESOLVED', 'dimCode': 'MD_PROJECT'}]
        result = self.prepare(turn, capture, {'purpose': 'QUERY', 'groupBy': ['分类'],
            'basis': {'kind': 'MEMBERS', 'memberDimensions': ['MD_PROJECT']}})
        self.assertIn('久其集团', result['contextText'])
        self.assertNotIn('示例项目', result['contextText'])
        self.assertEqual([s['confirmedSource']['scopeId'] for s in result['intentDraft']['dimensionScopes']], ['org'])

    def test_expanding_to_all_releases_old_root_instead_of_forcing_hierarchy(self):
        turn, capture, _ = self.fixture()
        turn.state['request'] = '查询所有单位的净利润预算'
        turn.state['inheritedDimensionScopes'] = []  # A selected archive need not have a session scope index.
        capture['response'] = {'fixture': 'receipt'}
        capture['request']['intentDraft']['sharedConditions'] = [{'text': '久其集团', 'sourceText': '久其集团'}]
        receipt = turn.service.sources.for_capture.return_value.raw_receipt.return_value
        receipt['data']['resultSets'][0]['targetId'] = 't'
        receipt['data']['scopeResolution'] = [{'id': 'org', 'status': 'RESOLVED', 'dimCode': 'MD_ORG'}]
        result = self.prepare(turn, capture, {'purpose': 'QUERY', 'intentDraft': {
            'dimensionScopes': [{'id': 'all', 'dimensionHint': '组织机构', 'selector': {'type': 'ALL'}}]}})
        self.assertNotIn('久其集团', result.get('contextText', ''))
        self.assertEqual(result['intentDraft']['sharedConditions'], [])
        self.assertEqual(result['intentDraft']['dimensionScopes'][0]['selector'], {'type': 'ALL'})

    def test_history_quote_cannot_restore_replaced_period_metric_or_form(self):
        turn, capture, request = self.fixture()
        turn.state['request'] = '改看二级单位25年营业收入预算'
        turn.state['followupContext']['changedFields'] = ['period', 'metric']
        request['intentDraft']['targets'][0].update(periodText='25年', businessPhrases=[{'text': '营业收入'}, {'text': '预算'}])
        result = self.prepare(turn, capture, request)
        for old in ['26年', '净利润', '利润表']:
            self.assertNotIn(old, result.get('contextText', ''))
        self.assertNotIn('formNames', result.get('scope', {}))
        self.assertNotIn('periodCode', result.get('scope', {}))
        self.assertIn('久其集团', result['contextText'])
        self.assertEqual(result['intentDraft']['dimensionScopes'][0]['sourceText'], capture['request']['question'])

    def test_native_scope_proof_retains_explicit_root_without_session_scope_index(self):
        turn, capture, _ = self.fixture()
        turn.state['inheritedDimensionScopes'] = []
        turn.state['previousQueryIntent'].pop('population')
        capture['response'] = {'fixture': 'receipt'}
        receipt = turn.service.sources.for_capture.return_value.raw_receipt.return_value
        receipt['data']['resultSets'][0]['targetId'] = 't'
        receipt['data']['scopeResolution'] = [{'id': 'org', 'status': 'RESOLVED', 'dimCode': 'MD_ORG'}]
        request = {'purpose': 'QUERY', 'intentDraft': {'dimensionScopes': [
            {'id': 'continued', 'dimensionHint': '组织机构',
             'selector': {'type': 'HIERARCHY', 'rootText': '久其集团', 'level': 2}}]}}
        result = self.prepare(turn, capture, request)
        self.assertIn('久其集团', result['contextText'])
        request['intentDraft']['dimensionScopes'][0]['selector']['rootText'] = '无关集团'
        with self.assertRaises(AnalysisError) as invalid:
            self.prepare(turn, capture, request)
        self.assertEqual(invalid.exception.code, 'QUERY_DRAFT_EVIDENCE_INVALID')

    def test_explicit_scope_codes_keep_confirmed_evidence_without_inventing_labels(self):
        turn, capture, request = self.fixture()
        capture['request']['scope'] = {'formCodes': ['LRB'], 'taskNames': ['年度二上']}
        capture['request']['question'] += '，年度二上'
        request.setdefault('scope', {})['formCodes'] = ['LRB']
        result = self.prepare(turn, capture, request)
        self.assertEqual(result['scope']['formCodes'], ['LRB'])
        self.assertNotIn('LRB', result['contextText'])
        self.assertNotIn('年度二上', result['contextText'])
        self.assertNotIn('taskNames', result['scope'])

    def test_inherited_reference_and_quote_cannot_be_fabricated_by_model(self):
        turn, _, _ = self.fixture()
        record = turn.state['inheritedDimensionScopes'][0]
        inherited = {**deepcopy(record['draft']), 'confirmedSource': record['confirmedSource']}
        for field, value in [('sourceText', '自行改写的原话'), ('confirmedSource', {'executionId': 'foreign', 'scopeId': 'org'})]:
            item = deepcopy(inherited)
            item[field] = value
            with self.assertRaises(AnalysisError):
                bind(turn, {'question': turn.state['request'], 'intentDraft': {'dimensionScopes': [item]}})

    def test_pending_context_preserves_confirmed_scope_and_recovers_legacy_snapshot(self):
        turn, _, _ = self.fixture()
        record = turn.state['inheritedDimensionScopes'][0]
        base = {'contextRef': 'base', 'kind': 'DELIVERED', 'status': 'DIRECT', 'intent': turn.state['previousQueryIntent'],
                'dimensionScopes': [record], 'subjectScope': turn.state['inheritedScope'], 'captureRefs': ['previous']}
        turn.state.update(mode='ANALYSIS', queryIntent={**base['intent'], 'grouping': '板块'},
                          businessContexts=[base], selectedContextRefs=['base'], activeBusinessContextRef='base')
        save_context(turn.state, 'INCOMPLETE')
        pending = turn.state['businessContexts'][-1]
        self.assertEqual(pending['dimensionScopes'], [record])
        self.assertEqual(pending['kind'], 'PENDING')
        for legacy in [False, True]:
            state = next_context_state(turn.state)
            chosen = next(item for item in state['businessContexts'] if item['contextRef'] == pending['contextRef'])
            if legacy:
                chosen['dimensionScopes'] = []
            state['request'] = '继续按板块口径分析二级单位'
            select_context(SimpleNamespace(state=state), {'mode': 'CONTINUE', 'contextRefs': [pending['contextRef']], 'userQuote': state['request']})
            self.assertEqual(state['inheritedDimensionScopes'], [record])

    def test_changed_dimension_is_not_resurrected_after_pending_task_resume(self):
        turn, _, _ = self.fixture()
        record = turn.state['inheritedDimensionScopes'][0]
        base = {'contextRef': 'base', 'kind': 'DELIVERED', 'status': 'DIRECT', 'intent': turn.state['previousQueryIntent'],
                'dimensionScopes': [record], 'subjectScope': turn.state['inheritedScope']}
        turn.state.update(mode='ANALYSIS', queryIntent={'population': '其他集团'}, businessContexts=[base],
                          selectedContextRefs=['base'], activeBusinessContextRef='base')
        turn.state['followupContext'] = {'mode': 'CONTINUE', 'changedDimensions': ['MD_ORG']}
        save_context(turn.state, 'INCOMPLETE')
        pending = turn.state['businessContexts'][-1]
        self.assertEqual(pending['dimensionScopes'], [])
        state = next_context_state(turn.state)
        state['request'] = '继续刚才的查询'
        select_context(SimpleNamespace(state=state), {'mode': 'CONTINUE', 'contextRefs': [pending['contextRef']], 'userQuote': state['request']})
        self.assertEqual(state['inheritedDimensionScopes'], [])
        self.assertEqual(state['basePendingDimensions'], ['MD_ORG'])

    def test_identical_nonretryable_failure_stops_but_unknown_execution_keeps_identity(self):
        owner = SimpleNamespace(key='owner')
        origin = {'originalToolName': 'execute_budget_query'}
        request = {'requestId': 'model', 'question': '分析二级单位', 'intentDraft': {}}
        key = logical_request(owner, 'turn', origin, request)
        progress = {'queryAttempts': {key: {'attempt': 0, 'status': 'FAILED', 'retryAllowed': False,
                    'executionId': 'failed', 'errorCode': 'QUERY_HIERARCHY_REQUIRED', 'recoveryAction': 'CORRECT_REQUEST'}}}
        store = SimpleNamespace(turn_progress=lambda owner, turn, action: action(progress), limits=SimpleNamespace(max_query_retries=2))
        with self.assertRaises(AnalysisError) as raised:
            prepare(store, owner, 'turn', origin, request)
        self.assertEqual(raised.exception.code, 'QUERY_EQUIVALENT_FAILURE')
        progress['queryAttempts'][key].update(status='IN_PROGRESS', recoveryAction='READ_STATUS')
        first, _ = prepare(store, owner, 'turn', origin, request)
        second, _ = prepare(store, owner, 'turn', origin, request)
        self.assertEqual(first['requestId'], second['requestId'])

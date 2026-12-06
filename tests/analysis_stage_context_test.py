import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock

from analysis_extension.model_materials import current_turn_input, remember_catalog_tool
from analysis_extension.models import AnalysisError
from analysis_extension.objectives import merge, for_selection, resolve_dependencies
from analysis_extension.query_context import QueryContexts
from analysis_extension.turn_completion import TurnCompletion


class QueryContextTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.contexts = QueryContexts()
        self.origin = {'resourceId': 'lease', 'serverName': 'server', 'connectionFingerprint': 'connection'}
        self.store = Mock()
        self.store.get_capture.side_effect = lambda owner, ref: {'response': self.captures[ref]}
        adapter = SimpleNamespace(raw_receipt=lambda value: value)
        sources = SimpleNamespace(for_capture=lambda capture: adapter)
        self.turn = SimpleNamespace(state={}, service=SimpleNamespace(owner='owner', store=self.store, sources=sources))
        self.captures, self.calls = {}, []
        self.entry = {'sourceId': 'budget', 'snapshotId': 'snapshot', 'queryable': True}
        self.pages = {None: {'directory': {'revision': '1', 'entries': [self.entry]}}}

    async def runner(self, turn, origin, tool, args):
        self.assertIs(turn, self.turn)
        self.assertEqual((origin, tool), (self.origin, 'get_context'))
        action = args['action']
        self.calls.append(action)
        ref = str(len(self.calls))
        await asyncio.sleep(0)
        if action == 'discover':
            self.captures[ref] = self.pages[args.get('contextDiscoveryCursor')]
        else:
            self.captures[ref] = {'session': {'context': {**self.entry, 'contextId': 'c'}, 'querySessionId': 's',
                'expiresAt': (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()}}
        return [ref], None

    async def bind(self, request=None):
        return await self.contexts.bind(self.turn, self.origin, request or {}, self.runner)

    async def test_unique_after_all_pages_opens_once_in_parallel(self):
        self.pages[None]['directory'].update(entries=[], nextCursor='page2')
        self.pages['page2'] = {'directory': {'revision': '1', 'entries': [self.entry]}}
        first, second = await asyncio.gather(self.bind(), self.bind())
        self.assertEqual(first, {'contextId': 'c', 'querySessionId': 's'})
        self.assertEqual(second, first)
        self.assertEqual(self.calls, ['discover', 'discover', 'open'])
        next(iter(self.turn.state['budgetQueryContexts'].values()))['expiresAt'] = '2000-01-01T00:00:00+00:00'
        await self.bind()
        self.assertEqual(self.calls.count('open'), 2)

    async def test_ambiguous_or_changed_directory_never_opens_first(self):
        self.pages[None]['directory']['nextCursor'] = 'page2'
        self.pages['page2'] = {'directory': {'revision': '1', 'entries': [{**self.entry, 'snapshotId': 'other'}]}}
        with self.assertRaises(AnalysisError) as ambiguous:
            await self.bind()
        self.assertEqual(ambiguous.exception.code, 'QUERY_SOURCE_SELECTION')
        self.assertEqual(len(ambiguous.exception.details['candidates']), 2)
        self.pages['page2']['directory']['revision'] = '2'
        with self.assertRaises(AnalysisError) as changed:
            await self.bind()
        self.assertEqual(changed.exception.code, 'QUERY_DIRECTORY_CHANGED')
        self.assertNotIn('open', self.calls)

    async def test_only_frozen_facts_inherit_their_context_without_discovery(self):
        self.turn.state.update(executionPolicy={'sourceQueries': False}, historyReferences=[
            {'role': 'PRIMARY', 'use': 'FACTS', 'sourceRef': 'historical'}])
        self.store.get_source_view.return_value = {'sourceIdentity': self.origin, 'selection': {'captureRef': 'old'}}
        self.captures['old'] = {'context': {'contextId': 'old-c'}, 'querySessionId': 'old-s'}
        self.assertEqual(await self.bind(), {'contextId': 'old-c', 'querySessionId': 'old-s'})
        self.turn.state['historyReferences'][0]['use'] = 'MEMBERS'
        with self.assertRaises(AnalysisError) as blocked:
            await self.bind()
        self.assertEqual(blocked.exception.code, 'EXECUTION_POLICY_BLOCKED')
        self.assertEqual(self.calls, [])


class StageTests(TestCase):
    def test_named_tool_selection_matches_the_declared_catalog(self):
        from jsonschema import ValidationError, validate
        from analysis_extension.tools import AnalysisTask

        names = ['AnalysisTask', 'AnalysisBuild', 'AnalysisPython']
        service = SimpleNamespace()
        turn = service.turn = TurnCompletion(service, {'mode': 'ANALYSIS', 'availableCatalogNames': names})
        task = AnalysisTask(service)
        self.assertEqual(turn.task(action='tools')['tools'], names)
        choice = {'action': 'tools', 'toolName': 'AnalysisPython'}
        for schema in (task.input_schema, task.model_input_schema):
            validate(choice, schema)
            with self.assertRaises(ValidationError):
                validate({**choice, 'action': 'status'}, schema)
        self.assertEqual(turn.task(**choice)['tools'], ['AnalysisPython'])
        self.assertIn('AnalysisPython', turn.state['selectedCatalogTools'])
        with self.assertRaises(AnalysisError) as caught:
            turn.task(action='tools', toolName='unknown')
        self.assertEqual(caught.exception.code, 'UNKNOWN_TOOL')

    def test_old_member_references_and_frozen_scope_survive_redeclaration(self):
        state = {'turnKey': 'restored', 'request': '分析单位预算完成率和入选单位的利润构成'}
        producer = {'capability': 'VALUES', 'question': '各单位的预算完成率'}
        child = {'capability': 'DATA_COMPOSITION', 'question': '入选单位的利润构成', 'membersFromObjective': 1}
        state['objectives'] = merge(state, [producer])
        producer_ref = state['objectives'][0]['objectiveRef']
        turn = TurnCompletion(None, state)
        stored, added = turn.task(mode='ANALYSIS', objectives=[{**child, 'membersFromObjective': producer_ref}])['objectives']
        self.assertEqual(added['membersFromObjective'], stored['objectiveRef'])
        state['objectives'][0]['sourceRef'] = 'selected-units'
        state['objectives'][1].update(resolvedMemberSource='selected-units', sourceRef='selected-units')
        old = deepcopy(state['objectives'])
        for declaration in ([producer, {**child, 'membersFromObjective': producer_ref}],
                            [{**producer, 'objectiveRef': producer_ref}], [producer],
                            [{**producer, 'sourceRef': 'selected-units'}], [producer, child]):
            with self.subTest(declaration=declaration):
                self.assertEqual(turn.task(mode='ANALYSIS', objectives=declaration)['objectives'], old)
        *retained, independent = turn.task(mode='ANALYSIS', objectives=[{**producer, 'sourceRef': 'other-units'}])['objectives']
        self.assertEqual(retained, old)
        self.assertEqual((independent['capability'], independent['sourceRef']), ('VALUES', 'other-units'))

    def test_each_explicit_objective_keeps_its_own_materials_in_detailed_comparisons(self):
        question = '分析预算完成率，并说明入选单位的利润与费用构成'
        state = {'turnKey': 'mixed', 'request': question}
        stand_alone = {'capability': 'VALUES', 'role': 'REFERENCE', 'question': '全集团的预算完成率'}
        filtering = {'capability': 'VALUES', 'question': '按单位比较预算和实际'}
        goals = [stand_alone, filtering] + [
            {'capability': 'DATA_COMPOSITION', 'question': name, 'membersFromObjective': 2}
            for name in ('入选单位的利润构成', '入选单位的费用构成')]
        turn = TurnCompletion(None, state)
        reference, producer, profit, expenses = turn.task(mode='ANALYSIS', objectives=goals)['objectives']
        self.assertEqual([reference['capability'], producer['capability']], ['VALUES', 'VALUES'])
        self.assertEqual([profit['membersFromObjective'], expenses['membersFromObjective']], [producer['objectiveRef']] * 2)
        prior = merge({'turnKey': state['turnKey']}, [stand_alone])
        self.assertEqual(reference, prior[0])
        self.assertEqual(turn.task(mode='ANALYSIS', objectives=[stand_alone])['objectives'],
                         [reference, producer, profit, expenses])
        for mode, request, expected in [('ANALYSIS', question, 'VALUES'),
                                        ('DIRECT', '查各单位预算完成率', 'VALUES'),
                                        ('REPORT', '只看完成率，列出各单位预算完成率', 'VALUES')]:
            with self.subTest(mode=mode, request=request):
                fresh = TurnCompletion(None, {'turnKey': 'single', 'request': request})
                item, = fresh.task(mode=mode, objectives=[stand_alone])['objectives']
                self.assertEqual(item['capability'], expected)

    def test_changing_member_source_releases_only_the_replaced_dependency(self):
        state = {'turnKey': 'switch', 'request': '分析预算完成率并解释选中单位的构成'}
        first = {'capability': 'VALUES', 'question': '第一批单位预算完成率'}
        second = {'capability': 'VALUES', 'question': '第二批单位预算完成率'}
        child = {'capability': 'DATA_COMPOSITION', 'question': '选中单位构成', 'membersFromObjective': 1}
        state['objectives'] = merge(state, [first, second, child])
        old, new, detail = state['objectives']
        detail['resolvedMemberSource'] = 'first-group'
        turn = TurnCompletion(None, state)
        independent, producer, rebound = turn.task(mode='ANALYSIS', objectives=[
            {**first, 'objectiveRef': old['objectiveRef']}, {**second, 'objectiveRef': new['objectiveRef']},
            {**child, 'objectiveRef': detail['objectiveRef'], 'membersFromObjective': new['objectiveRef']},
        ])['objectives']
        self.assertEqual(independent['objectiveRef'], old['objectiveRef'])
        self.assertEqual([independent['capability'], producer['capability']], ['VALUES', 'VALUES'])
        self.assertEqual(rebound['objectiveRef'], detail['objectiveRef'])
        self.assertEqual(rebound['membersFromObjective'], new['objectiveRef'])
        self.assertNotIn('resolvedMemberSource', rebound)

    def test_bad_comparison_member_dependencies_leave_the_declaration_retryable(self):
        turn = TurnCompletion(None, {'turnKey': 'retry', 'request': '先查各单位预算数和实际数，再分析预算完成率偏低单位的利润构成'})
        producer = {'capability': 'VALUES', 'question': '查各单位的预算数和实际数'}
        child = {'capability': 'DATA_COMPOSITION', 'question': '选中单位构成'}
        before = deepcopy(turn.state)
        for invalid in (0, 2, 3, True, {}, 'missing'):
            with self.subTest(invalid=invalid):
                with self.assertRaises(AnalysisError) as caught:
                    turn.task(mode='ANALYSIS', objectives=[producer, {**child, 'membersFromObjective': invalid}])
                self.assertEqual(caught.exception.code, 'INVALID_OBJECTIVE_DEPENDENCY')
                self.assertEqual(turn.state, before)
        with self.assertRaises(AnalysisError) as wrong_capability:
            turn.task(mode='ANALYSIS', objectives=[{**producer, 'capability': 'DATA_COMPOSITION'},
                                                  {**child, 'membersFromObjective': 1}])
        self.assertEqual(wrong_capability.exception.code, 'INVALID_OBJECTIVE_DEPENDENCY')
        self.assertEqual(turn.state, before)
        parent, corrected = turn.task(mode='ANALYSIS', objectives=[producer, {**child, 'membersFromObjective': 1}])['objectives']
        self.assertEqual([parent['capability'], corrected['capability']], ['VALUES', 'DATA_COMPOSITION'])
        self.assertEqual(corrected['membersFromObjective'], parent['objectiveRef'])

    def test_native_selection_error_distinguishes_business_rows_and_filtered_physical_rows(self):
        from unittest.mock import patch
        from analysis_extension.adapters.budget_batch import whole_metric_selection
        from analysis_extension.batch_scope import resolve_members
        entry = {'captureRef': 'c', 'stepId': 'step', 'batchId': 'b', 'columnNames': ['x','y'],
                 'rowIndicesOptional': True, 'disposition': 'SUCCEEDED'}
        selection = {'captureRef': 'c', 'stepId': 'step', 'batchId': 'b', 'columnNames': ['x'], 'rowIndices': [1]}
        table = {'data': {'columns': []}, 'exactRowMetrics': ['x','y']}
        self.assertEqual(whole_metric_selection(entry, 'PRIMARY')['columnNames'], ['x','y'])
        for optional in (True, False):
            item = {**entry, 'rowIndicesOptional': optional}
            with patch('analysis_extension.batch_scope.selected_tables', return_value=[(selection, table, '', {'x'}, set())]), \
                 patch('analysis_extension.adapters.budget_batch.selectors', return_value=[item]), \
                 self.assertRaises(AnalysisError) as caught:
                resolve_members(Mock(), {'c': {}}, [selection], {'memberDimension': 'dimension'}, 100)
            self.assertEqual(caught.exception.code, 'PREPARATION_NEEDS_SELECTION')
            details = caught.exception.details
            self.assertEqual(details['nativeRowsForColumns'], 1)
            self.assertEqual('ifUsingAllReturnedRows' in details, optional)
            self.assertEqual(whole_metric_selection(item,'REFERENCE') is not None, optional)
            if optional:
                self.assertNotIn('rowIndices', details['ifUsingAllReturnedRows'])

    def test_ready_report_tools_and_explicit_catalog(self):
        names = ['AnalysisTask', 'AnalysisBuild', 'AnalysisPublish', 'AnalysisPython', 'AnalysisInspect',
                 'QueryResultRead', 'source-query', 'extra']
        model = {'messages': [], 'tools': [{'name': k} for k in names]}
        def visible(**state):
            result = current_turn_input({'mode': 'ANALYSIS', **state}, model, {'source-query': 'execute_budget_query'})
            return {tool['name'] for tool in result['tools']}
        self.assertNotIn('AnalysisBuild', visible())
        self.assertIn('source-query', visible())
        self.assertIn('AnalysisBuild', visible(queryCaptureRefs=['receipt']))
        self.assertNotIn('source-query', visible(analysisRef='report'))
        self.assertEqual(visible(adoptedReportRef='report'), {'AnalysisTask', 'AnalysisPublish', 'AnalysisInspect', 'QueryResultRead'})
        self.assertEqual(visible(analysisRef='report', expandedToolCatalog=True), set(names))
        state = {'analysisRef': 'report', 'expandedToolCatalog': True}
        remember_catalog_tool(state, 'extra')
        self.assertIn('extra', visible(**state))
        self.assertNotIn('source-query', visible(**state))

    def test_pending_objective_cannot_expand_whole_source_and_rebind_uses_selected_members(self):
        from unittest.mock import patch
        state = {'turnKey': 'turn'}
        values = {'capability': 'VALUES', 'question': '满足条件的站点'}
        dependent = {'capability': 'DATA_COMPOSITION', 'question': '这些站点的产出', 'membersFromObjective': 1}
        state['objectives'] = merge(state, [values, dependent])
        analysis = state['objectives'][1]
        self.assertEqual(for_selection(state, {'role': 'PRIMARY', 'sourceRef': 'all'}), [])
        with patch('analysis_extension.objectives.dependency_sources', return_value=[
            {'sourceRef': k, 'rowCount': 2, 'label': k} for k in ('one', 'two')]):
            turn = SimpleNamespace(state=state)
            with self.assertRaises(AnalysisError) as ambiguous:
                resolve_dependencies(turn)
            self.assertEqual(ambiguous.exception.code, 'OBJECTIVE_MEMBER_SELECTION')
            for ref in ('one', 'two'):
                analysis['memberSourceRef'] = ref
                resolve_dependencies(turn)
                self.assertEqual(analysis['sourceRef'], ref)
                self.assertEqual(for_selection(state, {'role': 'PRIMARY', 'sourceRef': ref}), [analysis])
        with self.assertRaises(AnalysisError):
            merge(state, [{**dependent, 'membersFromObjective': {}}])
        both = merge({'turnKey':'another'}, [values, {**values, 'question':'另一批站点'},
                                             dependent, {**dependent, 'membersFromObjective':2}])
        self.assertEqual(len(both), 4)
        self.assertNotEqual(both[2]['objectiveRef'], both[3]['objectiveRef'])

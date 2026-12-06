"""Budget turns use explicit historical references and the active message boundary."""
from types import SimpleNamespace
from unittest import TestCase

from analysis_extension.history_references import bind, execution_view, trace_markdown
from analysis_extension.model_materials import current_turn_input
from analysis_extension.models import AnalysisError


class TurnInputBoundaryTests(TestCase):
    def test_report_continuation_selects_one_revision_and_explicit_older_link_is_honored(self):
        from analysis_extension.delivery import manifest_path
        stem = 'ana_' + 'a' * 32
        old, current = stem + ':2', stem + ':3'
        records = [{'contextRef': key, 'analysisRef': ref, 'kind': 'DELIVERED', 'status': 'READY'}
                   for key, ref in [('old', old), ('current', current)]]
        turn = SimpleNamespace(state={'request': '复审刚才修订的报告', 'businessContexts': records,
                                      'activeBusinessContextRef': 'current'})
        mention = {'use': 'REPORT', 'mention': '刚才修订的报告'}
        continuation = {'mode': 'CONTINUE', 'contextRefs': ['current']}
        self.assertEqual(bind(turn, [mention], declaration_context=continuation)[0]['analysisRef'], current)
        self.assertEqual(bind(turn, [mention])[0]['analysisRef'], current)
        with self.assertRaises(AnalysisError) as caught:
            bind(turn, [{**mention, 'contextRef': 'old'}])
        self.assertEqual(caught.exception.code, 'FOLLOWUP_CONTEXT_MISMATCH')
        turn.state['request'] = '请审查这份报告'
        ordinary = {'use': 'REPORT', 'mention': '这份报告'}
        with self.assertRaises(AnalysisError):
            bind(turn, [ordinary])
        self.assertEqual(bind(turn, [ordinary], declaration_context={'mode':'CONTINUE','contextRefs':['old']})[0]['analysisRef'], old)
        turn.state['request'] = '请审查这份报告 ' + manifest_path(old)
        self.assertEqual(bind(turn, [ordinary])[0]['analysisRef'], old)
        with self.assertRaises(AnalysisError):
            bind(turn, [ordinary], declaration_context=continuation)
        records.append({'contextRef': 'other', 'analysisRef': 'ana_'+'b'*32+':1', 'kind':'DELIVERED'})
        turn.state['request'] = '复审刚才修订的报告'
        with self.assertRaises(AnalysisError):
            bind(turn, [mention])

    def test_old_business_content_is_independent_of_history_length(self):
        system = SimpleNamespace(role='system', id='system')
        current = SimpleNamespace(role='user', id='now')
        tool_pair = [SimpleNamespace(role=role, id=role) for role in ('assistant', 'tool')]
        tools = [{'function': {'name': name}} for name in ('AnalysisTask', 'AnalysisBuild')]
        for count in (1, 20):
            previous = [SimpleNamespace(role='user', id=f'old-{i}') for i in range(count)]
            package = {'messages': [system, *previous, current, *tool_pair], 'tools': tools}
            fresh = current_turn_input({'userMessageIds': ['now']}, package)
            self.assertEqual(fresh['messages'], [system, current, *tool_pair])
            self.assertEqual(fresh['tools'], tools[:1])
            declared = current_turn_input({'mode': 'ANALYSIS', 'userMessageIds': ['now']}, package)
            self.assertEqual(declared['tools'], tools)
            self.assertEqual(len(package['messages']), count + 4)
        compressed = {'messages': [system, *tool_pair], 'tools': tools}
        self.assertEqual(current_turn_input({'mode': 'DIRECT', 'userMessageIds': ['now']}, compressed), compressed)

    def test_failed_source_retains_requested_scope_without_reusing_an_amount_or_overriding_new_work(self):
        current = SimpleNamespace(role='user', id='now')
        package = {'messages':[current], 'tools':[]}
        earlier = {'contextRef':'a','request':'查看管理费用中的检测费','toolFailures':[{'code':'SOURCE_TIMEOUT'}]}
        recent = {'contextRef':'b','request':'看这项费用 3 至 8 月的预实对比','toolFailures':[{'code':'SOURCE_TIMEOUT'}],
                  'answerPreview':'未经证实的旧金额'}
        state = {'userMessageIds':['now'], 'businessContexts':[earlier,recent]}
        for mode in (None,'ANALYSIS'):
            result = current_turn_input({**state,'mode':mode},package)
            note, question = result['messages']
            self.assertIs(question,current)
            self.assertIn('检测费',note.get_text_content())
            self.assertIn('3 至 8 月',note.get_text_content())
            self.assertNotIn('未经证实的旧金额',note.get_text_content())
        for selection in ({'followupContext':{'mode':'NEW'}},{'selectedContextRefs':['a']}):
            self.assertEqual([current],current_turn_input({**state,**selection},package)['messages'])
        recent['receiptCoverage']=['已有成功覆盖']
        self.assertEqual([current],current_turn_input({**state,'mode':'ANALYSIS'},package)['messages'])

    def test_native_retry_uses_only_matching_requested_members_and_calendar_range(self):
        from analysis_extension.result_coverage import requested_scope_terms
        record = {'contextRef':'b','request':'查看甲单位管理费用中检测费 2030 年 3 至 8 月的执行情况',
                  'toolFailures':[{'code':'SOURCE_TIMEOUT'}]}
        state = {'businessContexts':[record]}
        scope = {'kind':'RANGE', 'start':{'type':'MONTH','year':2030,'period':3},
                 'end':{'type':'MONTH','year':2030,'period':8}}
        request = {'scope':{'periodRequest':scope, 'bindings':[{'text':'管理费用'}]},
                   'intentDraft':{'dimensionScopes':[{'selector':{'members':['甲单位','乙单位']}}],
                                  'targets':[{'periodText':'2030年3—8月','businessPhrases':[{'text':'检测费'}]}]}}
        self.assertEqual({'管理费用','甲单位','检测费','2030年3—8月'},set(requested_scope_terms(state,request,set(),set())))
        self.assertEqual(['甲单位'],requested_scope_terms(state,request,{'period','form'},{'检测费'}))
        scope['end']['period'] = 12
        self.assertNotIn('2030年3—8月',requested_scope_terms(state,request,set(),set()))
        self.assertFalse(requested_scope_terms({**state,'followupContext':{'mode':'NEW'}},request,set(),set()))

    def test_execution_trace_requires_selected_conversation_record_and_preserves_failure(self):
        records = [{'contextRef': ref, 'request': name, 'turnKey': ref, 'status': 'INCOMPLETE',
                    'executionCaptureRefs': [], 'toolFailures': [{'code': 'DEPENDENCY_TIMEOUT'}]}
                   for ref, name in [('a', '查询甲'), ('b', '查询乙')]]
        turn = SimpleNamespace(state={'request': '解释前面的查询', 'businessContexts': records})
        with self.assertRaises(AnalysisError) as caught:
            bind(turn, [{'use': 'QUERY_TRACE', 'mention': '前面的查询'}])
        self.assertEqual(caught.exception.code, 'HISTORY_CONTEXT_SELECTION')
        chosen = bind(turn, [{'use': 'QUERY_TRACE', 'mention': '前面的查询', 'contextRef': 'a'}])
        self.assertEqual([item['contextRef'] for item in chosen], ['a'])
        material = trace_markdown(execution_view(turn, 'a'))
        self.assertIn('查询甲', material)
        self.assertIn('DEPENDENCY_TIMEOUT', material)
        self.assertNotIn('查询乙', material)
        with self.assertRaises(AnalysisError):
            execution_view(turn, 'another-session-context')

    def test_publication_schemas_follow_actual_artifacts_and_explicit_requests(self):
        from analysis_extension.turn_completion import TurnCompletion
        tools = [{'function': {'name': name}} for name in
                 ('AnalysisTask', 'AnalysisBuild', 'AnalysisInspect', 'SomeOtherSource', 'AnalysisPublish', 'AnalysisRenderReport')]
        package = {'messages': [], 'tools': tools}
        turn = TurnCompletion(SimpleNamespace(), {'mode': 'DIRECT', 'buildRefs': []})
        self.assertEqual(current_turn_input(turn.state, package)['tools'], tools[:4])
        for key in ('adoptedReportRef', 'analysisRef', 'buildRefs'):
            self.assertEqual(current_turn_input({**turn.state, key: ['saved']}, package)['tools'], tools)
        self.assertEqual(turn.task(action='tools')['status'], 'READY')
        self.assertEqual(current_turn_input(turn.state, package)['tools'], tools)
        self.assertEqual(current_turn_input({'mode': 'ANALYSIS'}, package)['tools'], tools[:4])

    def test_archived_failure_exposes_the_service_reason_without_requery(self):
        from analysis_extension.conversation_context import save_context
        state = {'turnKey': 'failed', 'request': '读取已知目标', 'failures': {'attempt': {
            'tool': 'execute_budget_query', 'state': 'error', 'error': {'code': 'DEPENDENCY_TIMEOUT',
            'message': '预算接口超时'}, 'request': {'unrelated': 'private-payload'}}}}
        save_context(state, 'INCOMPLETE')
        record = state['businessContexts'][0]
        wire = trace_markdown(execution_view(SimpleNamespace(state=state), record['contextRef']))
        self.assertIn('预算接口超时', wire)
        self.assertNotIn('private-payload', wire)

    def test_repeated_pronoun_in_an_old_question_is_not_a_source_identity(self):
        records = [{'contextRef': 'a', 'request': '分析这些企业的收入'}, {'contextRef': 'b', 'request': '查询新入选的企业'}]
        turn = SimpleNamespace(state={'request': '解释这些企业是怎么查的', 'businessContexts': records})
        with self.assertRaises(AnalysisError) as error:
            bind(turn, [{'use': 'QUERY_TRACE', 'mention': '这些企业'}])
        self.assertEqual(error.exception.code, 'HISTORY_CONTEXT_SELECTION')
        turn.state['request'] = '解释“分析这些企业的收入”的查询过程'
        selected = bind(turn, [{'use': 'QUERY_TRACE', 'mention': '分析这些企业的收入'}])
        self.assertEqual(selected[0]['contextRef'], 'a')

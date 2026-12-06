from copy import deepcopy
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from agentscope.app._background_recovery import offload_lease, tool_signature, wake_orphaned_offloads
from agentscope.app.message_bus import InMemoryMessageBus, MessageBusKeys
from agentscope.message import AssistantMsg, ToolCallBlock
from agentscope.state import AgentState
from analysis_extension.publication_recovery import recover_publications
from analysis_extension.review_control import progress
from analysis_extension.turn_completion import TurnCompletion
from analysis_presentation_fixtures import PresentationCase
from analysis_fixtures import OWNER


class PublicationWakeTests(IsolatedAsyncioTestCase):
    async def test_only_orphaned_owned_calls_wake_once(self):
        bus = InMemoryMessageBus()
        pending = {'p': {'tool': 'AnalysisPublish', 'signature': 'sig', 'resumeOnOpen': True},
                   'x': {'tool': 'other', 'signature': 'other'}}
        state = AgentState(middle_context={'background_tools_v1': pending, 'app_session_waiting_for_result': True})
        storage = SimpleNamespace(get_session=AsyncMock(return_value=SimpleNamespace(state=state)))
        summary = SimpleNamespace(parked_status='awaiting_external_result')
        async def reopen():
            await wake_orphaned_offloads(storage, bus, summary, 'owner', 'agent', 'session', {'AnalysisPublish'})
        async with bus.acquire_lock(offload_lease('session', 'p')):
            await reopen()
            self.assertEqual(await bus.queue_drain(MessageBusKeys.inbox('session')), [])
        await reopen()
        await reopen()
        entries = await bus.queue_drain(MessageBusKeys.inbox('session'))
        self.assertEqual([json.loads(payload['source'])['calls'] for _, payload in entries], [{'p': 'sig'}])
        storage.get_session.return_value = None
        await reopen()
        self.assertEqual(await bus.queue_drain(MessageBusKeys.inbox('session')), [])


class PublicationRecoveryTests(PresentationCase):
    async def test_startup_uses_persisted_wait_and_retires_only_the_observed_turn(self):
        from analysis_extension.maintenance import recover_waiting_publications
        from analysis_extension.store import AnalysisStore
        self.store.watch_publication(OWNER, 'first')
        reopened = AnalysisStore(self.store.root)
        sessions = SimpleNamespace(get_session_status=AsyncMock(return_value='awaiting_external_result'))
        await recover_waiting_publications(reopened, sessions)
        sessions.get_session_status.assert_awaited_once_with(OWNER.user_id, OWNER.agent_id, OWNER.session_id)
        self.assertEqual(reopened.waiting_publications(), [(OWNER, 'first')])
        async def new_turn(*args):
            self.store.watch_publication(OWNER, 'second')
            return 'idle'
        sessions.get_session_status.side_effect = new_turn
        await recover_waiting_publications(reopened, sessions)
        self.assertEqual(reopened.waiting_publications(), [(OWNER, 'second')])
        sessions.get_session_status.side_effect = None
        sessions.get_session_status.return_value = 'idle'
        await recover_waiting_publications(reopened, sessions)
        self.assertEqual(reopened.waiting_publications(), [])

    def parked(self, call, turn, args):
        state = AgentState()
        state.context.append(AssistantMsg('agent', [call]))
        state.middle_context['background_tools_v1'] = {call.id: {'tool': call.name,
            'signature': tool_signature(call.name, call.input), 'recoverDelivery': True}}
        turn.state.setdefault('publicationCalls', {})[call.id] = args['requestKey']
        return SimpleNamespace(state=state, name='agent')

    async def test_committed_report_recovers_exact_registration_and_no_second_publication(self):
        from analysis_closeout_recovery_test import CloseoutRecoveryTests
        case = CloseoutRecoveryTests()
        case.service, case.store = self.service, self.store
        turn = case.turn()
        built = await case.published(turn)
        ref = built['analysisRef']
        record = self.store.native_results(OWNER, turn.state['turnKey'])[-2]
        preview = json.loads(record['response']['content'][0]['text'])['repairRef']
        args = {'requestKey': 'frozen-call', 'analysisRef': ref, 'finalize': True}
        call = ToolCallBlock(id='interrupted', name='AnalysisPublish', input=json.dumps(args))
        agent = self.parked(call, turn, args)
        progress(turn, lambda state: state.setdefault('publicationWaits', {}).update(
            {'frozen-call': {'analysisRef': ref, 'previewRef': preview, 'workReady': True}}))
        turn.state.pop('delivery', None)
        with patch.object(self.service, 'publish', AsyncMock(side_effect=AssertionError('duplicate publication'))):
            await recover_publications(agent, turn)
            await recover_publications(agent, turn)
        self.assertTrue(turn.state['delivery']['registered'])
        self.assertEqual(turn.state['analysisRef'], ref)
        self.assertFalse(agent.state.middle_context['background_tools_v1'])
        self.assertEqual(sum(r['toolCallId']==call.id for r in self.store.native_results(OWNER, turn.state['turnKey'])), 1)

    async def test_existing_native_receipt_wins_and_missing_input_reports_interruption(self):
        from analysis_closeout_recovery_test import CloseoutRecoveryTests
        case = CloseoutRecoveryTests()
        case.service, case.store = self.service, self.store
        turn = case.turn()
        await case.published(turn)
        record = self.store.native_results(OWNER, turn.state['turnKey'])[-1]
        restored = TurnCompletion(self.service, {**deepcopy(turn.state), 'nativeReceipts': [], 'delivery': {}})
        args = {'requestKey': 'last'}
        call = ToolCallBlock(id=record['toolCallId'], name='AnalysisPublish', input=record['input'])
        agent = self.parked(call, restored, args)
        with patch.object(self.service, 'publish', AsyncMock(side_effect=AssertionError('duplicate publication'))):
            await recover_publications(agent, restored)
        self.assertTrue(restored.state['delivery']['registered'])
        bad = ToolCallBlock(id='missing', name='AnalysisPublish', input=json.dumps(args))
        agent = self.parked(bad, restored, args)
        agent.state.context.clear()
        await recover_publications(agent, restored)
        self.assertFalse(agent.state.middle_context['background_tools_v1'])
        self.assertEqual(restored.state['hostCloseout']['deliveryStatus'], 'PUBLICATION_INTERRUPTED')

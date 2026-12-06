"""Reconnect owner-scoped, replayable offloads when a parked session is opened."""
import hashlib
import json

from ..message import HintBlock
from ._bus_ops import deliver_to_inbox
from .message_bus import MessageBusKeys


def tool_signature(name, arguments):
    try:
        value = json.dumps(json.loads(arguments), sort_keys=True, ensure_ascii=False)
    except (ValueError, TypeError):
        value = str(arguments)
    return hashlib.sha256((name + '\n' + value).encode()).hexdigest()


def offload_lease(session_id, call_id):
    return f'{MessageBusKeys.bg_tasks(session_id)}:delivery:{call_id}'


async def wake_orphaned_offloads(storage, bus, summary, user_id, agent_id, session_id, allowed):
    if not allowed or not summary or summary.parked_status != 'awaiting_external_result':
        return
    if await bus.is_locked(MessageBusKeys.session_lock(session_id)):
        return
    session = await storage.get_session(user_id, agent_id, session_id)
    if not session or not session.state.middle_context.get('app_session_waiting_for_result'):
        return
    pending = session.state.middle_context.get('background_tools_v1', {})
    orphaned = {}
    legacy = None
    for call_id, item in pending.items():
        if item.get('tool') not in allowed or not item.get('signature'):
            continue
        if item.get('resumeOnOpen'):
            if await bus.is_locked(offload_lease(session_id, call_id)):
                continue
        else:
            # Older entries have no per-call lease. A registered task could
            # still be delivering its result, including on another worker.
            if legacy is None:
                legacy = await bus.registry_getall(MessageBusKeys.bg_tasks(session_id))
            if any(json.loads(v).get('tool_name') == item['tool'] for v in legacy.values()):
                continue
        orphaned[call_id] = item['signature']
    if not orphaned:
        return
    ticket = hashlib.sha256(json.dumps(orphaned, sort_keys=True).encode()).hexdigest()
    key = f'{MessageBusKeys.bg_tasks(session_id)}:wake:{ticket}'
    if not await bus.try_lock(key, ttl_secs=30):
        return
    try:
        hint = HintBlock(hint='恢复原会话中断的后台工具交付。',
                         source=json.dumps({'label': 'background_recovery', 'calls': orphaned}))
        await deliver_to_inbox(bus, user_id=user_id, agent_id=agent_id, session_id=session_id,
                               payload=hint.model_dump(mode='json'))
    except BaseException:
        await bus.unlock(key)
        raise

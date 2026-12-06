"""Resume the exact offloaded publication under its original session and turn."""
import json
import sqlite3
from time import perf_counter

from agentscope.app._background_recovery import tool_signature
from agentscope.message import HintBlock, TextBlock, ToolCallBlock, ToolResultState
from agentscope.tool import ToolResponse

from .models import AnalysisError
from .review_control import progress
from .tools import AnalysisPublish


async def recover_publications(agent, turn):
    pending = agent.state.middle_context.get('background_tools_v1', {})
    for call_id, item in list(pending.items()):
        if item.get('tool') != 'AnalysisPublish' or not item.get('recoverDelivery'):
            continue
        service = turn.service
        await service.authorize()
        key = turn.state.get('publicationCalls', {}).get(call_id)
        # A new user turn can supersede the parked turn before the wake arrives.
        if not key:
            pending.pop(call_id, None)
            continue
        try:
            records = service.store.native_results(service.owner, turn.state['turnKey'])
            record = next((r for r in records if r['toolCallId'] == call_id and r['toolName'] == item['tool']), None)
            if record:
                turn.restore_native_results(record['receiptRef'], call_id)
            else:
                await _resume_request(agent, turn, call_id, key, item)
        except (AnalysisError, OSError, sqlite3.Error, ValueError) as exc:
            reason = str(exc) if isinstance(exc, AnalysisError) else '原发布请求或草稿暂时无法读取。'
            turn.state['hostCloseout'] = {
                'status': 'PARTIAL', 'deliveryStatus': 'PUBLICATION_INTERRUPTED', 'issues': [],
                'answer': '报告发布在审查或交付阶段中断。已保存本轮的分析数据和草稿。' + reason}
        pending.pop(call_id, None)


async def _resume_request(agent, turn, call_id, key, item):
    source = item.get('requestInput')
    if source is None:
        source = next((b.input for msg in reversed(agent.state.context) if msg.role == 'assistant'
                       for b in msg.content if isinstance(b, ToolCallBlock) and b.name == item['tool'] and b.id == call_id), None)
    if not source or tool_signature(item['tool'], source) != item['signature']:
        raise AnalysisError('PUBLICATION_SOURCE_MISSING', '未找到与原调用一致的发布参数。')
    args = json.loads(source)
    if not isinstance(args, dict) or args.get('requestKey') != key:
        raise AnalysisError('PUBLICATION_REQUEST_MISMATCH', '发布请求与本轮任务登记不一致。')
    service = turn.service
    saved = progress(turn).get('publicationWaits', {}).get(key, {})
    preview = saved.get('previewRef')
    ref = saved.get('analysisRef') or args.get('analysisRef')
    if not preview and ref and (args.get('previewOnly') or args.get('finalize')):
        preview = service.store.matching_publication_proposal(service.owner, ref, args)
    committed_key = 'confirm-' + preview if preview and args.get('finalize') else key
    artifact = service.store.committed_publication(service.owner, committed_key, ref) if ref else None
    started = perf_counter()
    seq = turn.start_tool()
    if artifact:
        if not service.delivery:
            raise AnalysisError('PUBLICATION_DELIVERY_UNAVAILABLE', '报告已发布，展示服务暂不可用。')
        delivery = service.delivery.ensure(ref)
        value = {'analysisRef': ref, 'publicationState': 'PUBLISHED', 'delivery': delivery,
                 'reportDelivery': artifact.get('reportDelivery', {})}
        response = ToolResponse(id=call_id, state=ToolResultState.SUCCESS,
                                content=[TextBlock(text=delivery['markdown'])], metadata={'analysisNativeResult': value})
    else:
        if ref and not (args.get('reviewAction') or args.get('resumeReview')) and service.store.get_analysis(service.owner, ref).get('publicationState') == 'PUBLISHED':
            raise AnalysisError('PUBLICATION_REQUEST_MISMATCH', '这个版本已有其他发布记录，无法确认它与本次交付一致。')
        if preview and (args.get('previewOnly') or args.get('finalize')):
            args = {'repairRef': preview, 'repairs': [], 'requestKey': key,
                    'finalize': bool(args.get('finalize')), 'previewOnly': bool(args.get('previewOnly'))}
        elif (args.get('document') or {}).get('path'):
            raise AnalysisError('PUBLICATION_SOURCE_MISSING', '未找到该次提交冻结的文档，请确认要发布的稿件。')
        elif args.get('analysisRef') and ref != args['analysisRef'] and service._is_verification_of(ref, args['analysisRef']):
            args = {**args, 'analysisRef': ref}
        chunk = await AnalysisPublish(service).call(**args)
        state = ToolResultState.ERROR if chunk.state == ToolResultState.ERROR else ToolResultState.SUCCESS
        response = ToolResponse(id=call_id, content=chunk.content, metadata=chunk.metadata, state=state)
    call = ToolCallBlock(id=call_id, name=item['tool'], input=source)
    turn.record_tool_result(call, response, seq, (perf_counter() - started) * 1000)
    turn.observe(call, response)
    # The ordinary repair loop needs the actual diagnostics if review asks for edits.
    agent.state.append_context(agent.name, [HintBlock(hint='\n'.join(b.text for b in response.content if isinstance(b, TextBlock)),
                                                     source=json.dumps({'label': 'tool_output', 'backgroundToolCallId': call_id}))])

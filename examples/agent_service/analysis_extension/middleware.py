"""One owner context for capture, analysis tools and protocol guidance."""

import asyncio
import json
from datetime import datetime
from time import perf_counter

from agentscope.middleware import MiddlewareBase
from agentscope.message import Msg, AssistantMsg, HintBlock, TextBlock, ToolCallBlock
from agentscope.event import (ReplyEndEvent, HintBlockEvent, ModelCallStartEvent, ToolCallStartEvent,
    TextBlockStartEvent, TextBlockDeltaEvent, TextBlockEndEvent,
    DataBlockStartEvent, DataBlockDeltaEvent, DataBlockEndEvent)
from agentscope.types import ReplyFinishedReason, ErrorInfo, ErrorType
from agentscope.tool import ToolChoice, ToolChunk, ToolResponse

from .capture import ReceiptCapture
from .service import AnalysisService
from .tools import AnalysisTask, AnalysisBuild, AnalysisPython, AnalysisInspect, AnalysisPublish, AnalysisRenderReport, AnalysisFollowUp, QueryResultRead
from .capture import leased_mcp_origin
from .models import AnalysisError, digest
from .actions import readonly_capability
from .turn_completion import (TurnCompletion, current_turn, candidate_text, review_answer,
    review_query_answer, query_evidence, issue, REVIEW_PROMPT, QUERY_REVIEW_PROMPT, MONEY_UNIT_POLICY, SUPPLEMENTAL_ANALYSIS_POLICY)


def _format_query_events(events, evidence):
    """Keep the same text block IDs and other attachments when formatting an approved reply."""
    from .report_markdown import format_query_markdown
    deltas = {}
    for index, event in enumerate(events):
        if isinstance(event, TextBlockDeltaEvent):
            deltas.setdefault(event.block_id, []).append(index)
    skip = set()
    for first, *rest in deltas.values():
        text = events[first].delta + ''.join(events[i].delta for i in rest)
        rendered = format_query_markdown(text, evidence)
        if rendered != text:
            events[first] = events[first].model_copy(update={'delta': rendered})
            skip.update(rest)
    if skip:
        events[:] = [event for i, event in enumerate(events) if i not in skip]


class AnalysisMiddleware(MiddlewareBase):
    def __init__(self, store, owner, resource_ids, authorize, rules=None, number_formats=None, skill_versions=None, delivery=None, actions_enabled=False, finding_rules=None, sources=None, render_checker=None, web_ui_url=None):
        self.capture = ReceiptCapture(store, owner, frozenset(resource_ids), authorize, number_formats, sources)
        self.service = AnalysisService(store, owner, authorize, rules, skill_versions, delivery, actions_enabled, finding_rules,
                                       sources=sources, render_checker=render_checker)
        self.service.web_ui_url = web_ui_url
        self.capture.action_ref_provider = lambda: self.service.actions.active_ref
        self.service.turn = None
        self.capture.turn_key_provider = lambda: self.service.turn.state.get('turnKey') if self.service.turn else None
        self.capture.query_cache_provider = lambda: self.service.turn.state.setdefault('sourceQueryCache', {}) if self.service.turn else None
        self.capture.task_context_provider = self._source_task_context
        from .query_context import QueryContexts
        self.query_contexts = QueryContexts()
        from .followup_scope import prepare_request
        self.capture.request_preparer = lambda origin, request: prepare_request(self.service.turn, origin, request) if self.service.turn else request
        self.answer_reviewer = review_answer
        self.query_reviewer = review_query_answer

    def _source_task_context(self):
        """把用户真实问题和已声明的承接范围随原始资料交给模型，不生成业务流程。"""
        if self.service.turn is None:
            return {}
        from .followup_scope import review_context
        turn = self.service.turn
        return {'userRequest': turn.state['request'], 'queryIntent': turn.state.get('queryIntent', {}),
                'intentRevision': turn.state.get('intentRevision', 0), 'inputSetVersion': turn.state.get('inputSetVersion'),
                'followupScope': review_context(turn)}

    async def on_reply(self, agent, input_kwargs, next_handler):
        from .execution_progress import stream_progress
        async for event in stream_progress(self.service, agent, self._on_reply(agent, input_kwargs, next_handler)):
            yield event

    async def _on_reply(self, agent, input_kwargs, next_handler):
        from .review_budget import ReviewBudgetConfig
        self.service.review_budget = ReviewBudgetConfig.from_environment(getattr(agent, 'model', None))
        runtime = self.service.actions
        terminal_error = None
        terminal_summary = False
        delivered_at = None
        candidate_events, approved_ids, approved_blocks = [], set(), []
        if agent is not None and hasattr(getattr(agent, 'state', None), 'middle_context'):
            saved = current_turn(agent.state, input_kwargs.get('inputs'), self.service)
            self.service.turn = TurnCompletion(self.service, saved) if saved else None
        preview_turn = self.service.turn
        async def review_preview(artifact):
            # 审查的是已经冻结、与最终发布相同的页面，模型输入不含执行指令。
            return await self.answer_reviewer(agent, preview_turn, artifact, '')
        self.service.preview_reviewer = review_preview if self.service.turn is not None else None
        async def review_material(prompt, payload):
            from .turn_completion import _model_review
            from .review_budget import use_budget
            with use_budget(self.service.review_budget):
                return await _model_review(agent, prompt, payload)
        self.service.material_reviewer = review_material if self.service.turn is not None else None
        async def verify_sources(tasks):
            await self._verify_sources(agent, preview_turn, tasks)
        self.service.verification_runner = verify_sources if preview_turn is not None else None
        async def prepare_source(turn, capture, tool_name, arguments):
            if turn is not preview_turn or self.service.turn is not turn:
                raise AnalysisError('PREPARATION_TURN_CHANGED', '当前提问已切换，原提问的材料保持独立。')
            return await self._call_readonly_source(agent, turn, capture, tool_name, arguments)
        self.service.budget_preparation.runner = prepare_source if preview_turn is not None else None
        async def allocation_operands(turn, origin, snapshot, request):
            from .execution_policy import require
            require(turn, 'sourceQueries', 'execute_budget_query')
            refs, error = await prepare_source(turn, origin, 'get_context',
                {'contractVersion': '2.0', 'action': 'open', **snapshot})
            if error or not refs:
                raise AnalysisError('ALLOCATION_SOURCE_UNAVAILABLE', '未取得分月编制所用预算来源的上下文。', error)
            saved = self.service.store.get_capture(self.service.owner, refs[-1])
            session = self.service.sources.for_capture(saved).raw_receipt(saved['response']).get('session') or {}
            ctx = session.get('context') or {}
            if not ctx.get('contextId') or not session.get('querySessionId') or any(ctx.get(k) != v for k, v in snapshot.items()):
                raise AnalysisError('QUERY_CONTEXT_MISMATCH', '本轮未打开历史版对应的预算快照。')
            if self.service.turn is not turn or turn is not preview_turn:
                raise AnalysisError('TASK_TURN_CHANGED', '当前提问已经切换。')
            args = {**request, 'contextId': ctx['contextId'], 'querySessionId': session['querySessionId']}
            refs, error = await self._call_readonly_source(agent, turn, origin, 'execute_budget_query', args, allocation_operand=True)
            if error or not refs:
                raise AnalysisError('ALLOCATION_SOURCE_UNAVAILABLE', '分月编制所需的预算或实际取数尚未成功。', error)
            return self.service.store.get_capture(self.service.owner, refs[-1])
        self.service.allocation_reader = allocation_operands if preview_turn is not None else None
        async def calendar_read(turn, requests):
            from .allocation_calendar import calendar_origin
            from .execution_policy import require
            require(turn, 'sourceQueries', 'get_context')
            available = await agent.toolkit._get_available_tools(agent.state.tool_context.activated_groups)
            origins = [origin for registration in available.values()
                       if (origin := leased_mcp_origin(registration.tool, self.capture.resource_ids))
                       and origin['originalToolName'] == 'get_context'
                       and getattr(self.service.sources.for_tool(registration.tool, origin), 'adapter_id', None) == 'budget-v2']
            origin = calendar_origin(self.service, turn, origins)
            refs, error = await prepare_source(turn, origin, 'get_context',
                {'contractVersion': '2.0', 'action': 'resolvePeriods', 'periodRequests': requests})
            if error or not refs:
                raise AnalysisError('ALLOCATION_CALENDAR_UNAVAILABLE', '预算应用未能确认所选期间的业务月份。', error)
            saved = self.service.store.get_capture(self.service.owner, refs[-1])
            return refs[-1], self.service.sources.for_capture(saved).raw_receipt(saved['response'])
        self.service.calendar_reader = calendar_read if preview_turn is not None else None
        async def repeat_read(turn, origin, arguments):
            if turn is not preview_turn or self.service.turn is not turn:
                raise AnalysisError('TASK_TURN_CHANGED', '当前提问已经切换。')
            args = await self.query_contexts.bind(turn, origin, arguments, prepare_source)
            return await self._call_readonly_source(agent, turn, origin, 'execute_budget_query', args, public_query=True)
        self.service.requery_reader = repeat_read if preview_turn is not None else None
        async def comparison_read(turn, arguments):
            available = await agent.toolkit._get_available_tools(agent.state.tool_context.activated_groups)
            origins = [origin for registration in available.values()
                       if (origin := leased_mcp_origin(registration.tool, self.capture.resource_ids))
                       and origin['originalToolName'] == 'execute_budget_query'
                       and readonly_capability(registration.tool, origin, self.capture.sources)]
            if len(origins) != 1:
                raise AnalysisError('QUERY_SOURCE_SELECTION', '请在已授权连接中选择本次比较的数据来源。')
            return await repeat_read(turn, origins[0], arguments)
        self.service.comparison_reader = comparison_read if preview_turn is not None else None
        self.capture.bind_query_context = (lambda origin, request: self.query_contexts.bind(
            preview_turn, origin, request, prepare_source)) if preview_turn is not None else None
        if self.service.actions_enabled:
            await self.service.authorize()
            runtime.store.recover_action_runs(runtime.owner)
            inputs = input_kwargs.get("inputs")
            messages = inputs if isinstance(inputs, list) else [inputs]
            users = [m for m in messages if isinstance(m, Msg) and m.role == "user"]
            runtime.user_text = "\n".join(b.text for m in users for b in m.content if getattr(b, "type", None) == "text")
            runtime.turn_ref = digest([m.id for m in users]) if users and all(b.type == "text" for m in users for b in m.content) else None

            async def capabilities():
                available = await agent.toolkit._get_available_tools([g.name for g in agent.toolkit.tool_groups])
                found = []
                for registration in available.values():
                    tool = registration.tool
                    origin = leased_mcp_origin(tool, self.capture.resource_ids)
                    capability = readonly_capability(tool, origin, self.capture.sources)
                    if capability:
                        found.append(capability)
                return found
            runtime.capability_provider = capabilities
        try:
            async for event in next_handler(**input_kwargs):
                if self.service.turn is not None:
                    if isinstance(event, HintBlockEvent):
                        self._observe_background_completion(event.source)
                    # 只缓存当前候选的可交付内容。工具、审批和运行事件仍正常流转。
                    if isinstance(event, (ModelCallStartEvent, ToolCallStartEvent)):
                        candidate_events.clear()
                    if isinstance(event, (TextBlockStartEvent, TextBlockDeltaEvent, TextBlockEndEvent,
                                          DataBlockStartEvent, DataBlockDeltaEvent, DataBlockEndEvent)):
                        candidate_events.append(event)
                        if event.block_id == self.service.turn.state.get('streamedQueryBlock'):
                            yield event
                        continue
                if isinstance(event, ReplyEndEvent) and self.service.turn is not None:
                    if (event.finished_reason == ReplyFinishedReason.EXCEED_MAX_ITERS
                            and not agent.state.middle_context.get('background_tools_v1')
                            and self._checked_closing_closeout('ITERATION_LIMIT')):
                        event.finished_reason = ReplyFinishedReason.COMPLETED
                    if event.finished_reason == ReplyFinishedReason.COMPLETED:
                        status = await self._check_end(agent, candidate_events)
                        if self.service.turn.state.get('hostCloseout') and status['status'] in ('DIRECT', 'READY', 'PARTIAL', 'BLOCKED'):
                            # 完成检查发生在模型正文之后；事实摘要使用宿主文本替换未经确认的候选。
                            if not any(item.block_id == self.service.turn.state.get('streamedQueryBlock') for item in candidate_events):
                                block = TextBlock(text=self.service.turn.state['hostCloseout']['answer'])
                                candidate_events = [TextBlockStartEvent(reply_id=event.reply_id, block_id=block.id),
                                    TextBlockDeltaEvent(reply_id=event.reply_id, block_id=block.id, delta=block.text),
                                    TextBlockEndEvent(reply_id=event.reply_id, block_id=block.id)]
                        self.service.turn.state['lastCheck'] = status
                        event.metadata['analysisCompletion'] = {k: v for k, v in status.items() if k in ('status', 'analysisRef', 'semanticReview', 'reportDelivery', 'deliveryStatus', 'reason', 'pendingToolCallIds')}
                        event.metadata['analysisPerformance'] = self._performance()
                        if status['status'] == 'WAITING':
                            candidate_events.clear()
                        if status['status'] == 'INCOMPLETE':
                            candidate_events.clear()
                            saved = self.service.turn.state
                            capacity_blocked = status.get('semanticReview') == 'UNAVAILABLE' or any(item['code'] in ('REVIEW_CAPACITY', 'BACKGROUND_EVIDENCE_UNAVAILABLE', 'ANALYSIS_RETRY_LIMIT') for item in status['issues'])
                            if capacity_blocked or saved['nudges'] >= 3 or agent.state.cur_iter >= agent.react_config.max_iters:
                                event.finished_reason = ReplyFinishedReason.ERROR
                                event.error = ErrorInfo(type=ErrorType.COMPLETION_CHECK, message='答复尚未通过完成检查，已停止本次自动补做。未完成项：' + '；'.join(i['message'] for i in status['issues'])[:1600])
                                terminal_error = event.error
                            else:
                                saved['nudges'] += 1
                                instruction = (
                                    '<system-reminder>本轮尚未完成。这是宿主内部检查，不是用户的新问题。'
                                    '未通过检查的候选答复尚未向用户展示，下一版答复将整体替换它。核对以下问题与实际来源，'
                                    '复用已有正确数据、计算和仍适用的内容，只修正实质问题，直接回应原始用户请求。'
                                    '普通文字答复须输出可独立阅读的完整替代答复，保留本题所需的完整列表、排序、图表和关键说明；'
                                    '不要只输出修改说明，不能用“上表不变”“仅修正如下”引用本轮未发布的草稿。'
                                    '例如排序表正确、表后统计说明有错时，修正说明后仍须交付完整排序表，无须重新查询正确数据。'
                                    'DOCUMENT 报告保持现有局部编辑与发布流程，以修正后的完整页面交付；'
                                    '已由有效发布报告承载的内容，通过真实报告入口交付即可，不必在聊天中重复图表。'
                                    '不复述内部登记、文件检查或修订过程，不称“你指出”。'
                                    '保持本轮类型与目标：DIRECT 按已声明展示方式交付；ANALYSIS/REPORT 使用 DOCUMENT，不得降级成文字绕过。'
                                    '不删减目标，不增加本题不需要的图表或分析，不因措辞润色重复取数、计算或扩大范围。'
                                    '工具参数错误先读协议修正；真实外部障碍可用 AnalysisTask(blocked) 引用失败调用并说明。\n'
                                    + json.dumps(status, ensure_ascii=False) + '</system-reminder>')
                                hint = HintBlock(hint=instruction, source=json.dumps({'label': 'System', 'sublabel': 'Completion check'}))
                                agent.state.append_context(agent.name, [hint])
                                yield HintBlockEvent(reply_id=agent.state.reply_id, block_id=hint.id, source=hint.source, hint=instruction)
                                continue
                    else:
                        # Interrupted/error/limited replies have no final approval.
                        # Persist the same terminal verdict as the stream, rather
                        # than reusing a check from an earlier candidate/resume.
                        status = {'status': 'INCOMPLETE', 'reason': (
                            'ITERATION_LIMIT' if event.finished_reason == ReplyFinishedReason.EXCEED_MAX_ITERS
                            else str(event.finished_reason))}
                        if self.service.turn.state.get('analysisRef'):
                            status['analysisRef'] = self.service.turn.state['analysisRef']
                        if (event.finished_reason == ReplyFinishedReason.ERROR and event.error
                                and event.error.type in (ErrorType.CONNECTION, ErrorType.UPSTREAM)):
                            status.update(reason='UPSTREAM_INTERRUPTED', semanticReview='NOT_REVIEWED')
                            terminal_error = event.error
                        self.service.turn.state['lastCheck'] = status
                        event.metadata['analysisCompletion'] = status.copy()
                        candidate_events.clear()
                    # 通过检查后才发布正文；失败、取消、迭代耗尽和等待状态均不泄露草稿。
                    if (event.finished_reason == ReplyFinishedReason.COMPLETED
                            and (status['status'] in ('DIRECT', 'READY', 'PARTIAL')
                                 or status['status'] == 'BLOCKED' and self.service.turn.state.get('hostCloseout'))):
                        from .followup_scope import remember_subject
                        from .turn_completion import candidate_text
                        closeout = self.service.turn.state.get('hostCloseout') or {}
                        delivered = Msg(id=event.reply_id, name=agent.name, role='assistant', content=[])
                        for item in candidate_events:
                            delivered.append_event(item)
                        self.service.turn.state['deliveredAnswer'] = (closeout.get('answer') or
                            '\n'.join(block.text for block in delivered.content if isinstance(block, TextBlock)) or candidate_text(agent))
                        if status['status'] != 'BLOCKED':
                            remember_subject(self.service.turn, status)
                            from .condition_context import confirm_reused
                            try:
                                await confirm_reused(self.service.turn, prepare_source)
                            except AnalysisError as failure:
                                self.service.turn.state['conditionSelectionError'] = failure.as_dict()
                                event.metadata['conditionSelectionError'] = failure.as_dict()
                        approved_ids = {item.block_id for item in candidate_events
                                        if isinstance(item, (TextBlockStartEvent, DataBlockStartEvent))}
                        # 模型内部 Msg 与 SSE 文本块的 ID 不同；按实际发布事件还原，
                        # 确保历史消息、最终 Msg 和前端流式显示使用同一组内容及 ID。
                        for item in candidate_events:
                            if item.block_id != self.service.turn.state.get('streamedQueryBlock'):
                                yield item
                        approved_blocks = delivered.content
                    else:
                        approved_ids = set()
                        approved_blocks = []
                        if terminal_error is not None:
                            # 失败也交付宿主生成的状态说明；不放出未通过核验的模型草稿。
                            from .turn_completion import terminal_summary_text
                            answer = terminal_summary_text(self.service.turn.state, status)
                            if status.get('reason') == 'UPSTREAM_INTERRUPTED':
                                safe = self._verified_source_summary('UPSTREAM_INTERRUPTED')
                                answer = '模型服务连接中断，本轮分析未完成。' + ('\n\n' + safe['answer'] if safe else '')
                            block = TextBlock(text=answer)
                            self.service.turn.state['deliveredAnswer'] = answer
                            approved_ids, approved_blocks = {block.id}, [block]
                            terminal_summary = True
                            yield TextBlockStartEvent(reply_id=event.reply_id, block_id=block.id)
                            yield TextBlockDeltaEvent(reply_id=event.reply_id, block_id=block.id, delta=block.text)
                            yield TextBlockEndEvent(reply_id=event.reply_id, block_id=block.id)
                    event.metadata['analysisCompletion']['turnKey'] = self.service.turn.state['turnKey']
                    # 候选答案结束后还有独立审查，最终结束时间必须包含审查及发布。
                    delivered_at = datetime.now()
                    event.created_at = delivered_at.isoformat()
                    closeout = self.service.turn.state.get('hostCloseout') or {}
                    event.metadata['deliveryTiming'] = {'completedAt': delivered_at.isoformat(),
                        **{k: closeout[k] for k in ('tablesShownAt', 'summaryFinishedAt') if k in closeout}}
                    event.metadata['presentation'] = {'answer_block_ids': [block.id for block in approved_blocks],
                        'final_only': True, 'terminal_summary': terminal_summary}
                    candidate_events.clear()
                if isinstance(event, Msg) and self.service.turn is not None:
                    # 内部上下文保留修正证据，发送及持久化的用户消息只包含已发布正文。
                    event = event.model_copy(deep=True)
                    event.content = [block for block in event.content if block.type not in ('text', 'data')] + approved_blocks
                    event.metadata['presentation'] = {'answer_block_ids': [block.id for block in event.content
                        if block.type in ('text', 'data') and block.id in approved_ids], 'final_only': True,
                        'terminal_summary': terminal_summary}
                    if terminal_error is not None:
                        event.finished_reason, event.error = ReplyFinishedReason.ERROR, terminal_error
                    elif (event.finished_reason == ReplyFinishedReason.EXCEED_MAX_ITERS
                          and (self.service.turn.state.get('hostCloseout') or {}).get('deliveryStatus') == 'VERIFIED_FORECAST'):
                        event.finished_reason = ReplyFinishedReason.COMPLETED
                    checked = self.service.turn.state.get('lastCheck')
                    if checked:
                        event.metadata['analysisCompletion'] = {k: v for k, v in checked.items() if k in ('status', 'analysisRef', 'semanticReview', 'reportDelivery', 'deliveryStatus', 'reason', 'pendingToolCallIds')}
                        event.metadata['analysisCompletion']['turnKey'] = self.service.turn.state['turnKey']
                    # The candidate Msg was assembled before the independent
                    # review; retain that review's actual token usage too.
                    event.usage = agent._get_reply_usage()
                    event.metadata['analysisPerformance'] = self._performance()
                    if delivered_at is not None:
                        event.finished_at = delivered_at
                        closeout = self.service.turn.state.get('hostCloseout') or {}
                        event.metadata['deliveryTiming'] = {'completedAt': delivered_at.isoformat(),
                            **{k: closeout[k] for k in ('tablesShownAt', 'summaryFinishedAt') if k in closeout}}
                reason = str(getattr(event, "finished_reason", ""))
                if reason == "interrupted":
                    runtime.finish("CANCELLED", "USER_OR_HOST_INTERRUPTED")
                elif reason == "error":
                    runtime.finish("FAILED", "HOST_REPLY_FAILED")
                yield event
        except (asyncio.CancelledError, GeneratorExit):
            runtime.finish("CANCELLED", "USER_OR_HOST_INTERRUPTED")
            raise
        except Exception:
            runtime.finish("FAILED", "HOST_REPLY_FAILED")
            raise
        finally:
            runtime.finish()

    def _performance(self):
        from .review_control import sync_review_metrics, progress
        turn = self.service.turn
        saved = progress(turn)
        sync_review_metrics(turn, saved)
        return {'tools': saved.get('tools', turn.state.get('toolPerformance', {})),
                'stages': saved.get('stages', {}),
                'repairCounts': saved.get('repairCounts', {}),
                'review': turn.state.get('analysisReviewProgress', {}),
                'queryReview': turn.state.get('queryReviewProgress', {}),
                'queryReadFocusAttempts': saved.get('queryReadFocus', {}).get('attempts', 0),
                'reviewModelCalls': saved.get('reviewModelCalls', []),
                'modelCloseout': {key: value for key, value in saved.get('modelCloseout', {}).items()
                                 if key in ('outcome', 'elapsedMs')},
                'reasoning': saved.get('reasoning', turn.state.get('reasoningPerformance', {})),
                'reviewTotals': turn.state.get('analysisReviewTotals', {}),
                'reviewAttempts': turn.state.get('analysisReviewAttempts', [])}

    async def _check_end(self, agent, candidate_events=None):
        turn = self.service.turn
        await self.service.authorize()
        pending = agent.state.middle_context.get('background_tools_v1', {})
        if pending:
            if any(item.get('tool') == 'AnalysisPublish' for item in pending.values()):
                from copy import deepcopy
                checkpoint = {'turn': deepcopy(turn.state), 'pending': deepcopy(pending)}
                await asyncio.to_thread(self.service.store.watch_publication, self.service.owner, turn.state['turnKey'], checkpoint)
            return {'status': 'WAITING', 'issues': [], 'pendingToolCallIds': list(pending)}
        turn.recover_background_evidence()
        if turn.state.get('hostCloseout'):
            return {key: value for key, value in turn.state['hostCloseout'].items() if key != 'answer'}
        if turn.state.get('backgroundEvidenceErrors'):
            return {'status': 'INCOMPLETE', 'semanticReview': 'UNAVAILABLE',
                    'issues': list(turn.state['backgroundEvidenceErrors'].values())}
        if turn.state.get('comparisonPlan') and turn.state.get('mode') == 'DIRECT':
            from .direct_query_delivery import source_answer
            comparison = await asyncio.to_thread(source_answer, turn, at_reply_end=True)
            if comparison and comparison.get('incomplete'):
                from .review_control import progress
                saved = {'answer': comparison['answer'], 'status': 'PARTIAL', 'semanticReview': 'NOT_REVIEWED',
                         'deliveryStatus': 'INCOMPLETE_COMPARISON', 'issues': [], 'deliveredCaptureRefs': comparison['refs']}
                progress(turn, lambda item: item.update(closeout=saved))
                turn.state['hostCloseout'] = saved
                return {k: v for k, v in saved.items() if k != 'answer'}
        await self._register_reviewed_export()
        status = turn.check()
        if status['status'] == 'BLOCKED':
            from .review_control import progress
            from .turn_completion import terminal_summary_text
            from .direct_query_delivery import source_answer
            result = await asyncio.to_thread(source_answer, turn, at_reply_end=True)
            if result and result.get('emptyStatus') and result.get('resolvedBlocker'):
                turn.state.pop('blocked', None)
                saved = {'status': 'DIRECT', 'semanticReview': 'NOT_REVIEWED', 'issues': [],
                         'reason': result['emptyStatus'], 'deliveryStatus': result['emptyStatus'],
                         'answer': result['answer'], 'deliveredCaptureRefs': result['refs']}
                progress(turn, lambda item: item.update(closeout=saved))
                turn.state['hostCloseout'] = saved
                return {k: v for k, v in saved.items() if k != 'answer'}
            safe = self._verified_source_summary('BLOCKED')
            saved = {**safe, 'status': 'BLOCKED', 'semanticReview': 'NOT_REVIEWED',
                     'reason': 'BLOCKER_CONFIRMED', 'issues': [],
                     'answer': safe.get('answer') or terminal_summary_text(turn.state, status)}
            progress(turn, lambda item: item.update(closeout=saved))
            turn.state['hostCloseout'] = saved
            return {k: v for k, v in saved.items() if k != 'answer'}
        if status['status'] not in ('DIRECT', 'READY', 'PARTIAL'):
            return status
        if status.get('analysisRef') and turn.state.get('adoptedReportRef'):
            self._approved_delivery(status)
            if turn.state.get('hostCloseout'):
                return {key: value for key, value in turn.state['hostCloseout'].items() if key != 'answer'}
        if status.get('analysisRef'):
            saved_artifact = self.service.store.get_analysis(self.service.owner, status['analysisRef'])
            if saved_artifact.get('reportDelivery'):
                from .report_review import current_delivery, review_summary
                metadata = current_delivery(self.service.store, self.service.owner, saved_artifact['reportDelivery'])
                if metadata['mode'] in ('PENDING_REVIEW', 'REQUIRES_REVISION') and metadata['semanticReview'] != 'PASS':
                    from .report_review import document_revision
                    from .review_control import closeout_reason
                    if (turn.state.get('nudges', 0) < 3 and not closeout_reason(turn)
                            and (revision := document_revision(self.service, saved_artifact, metadata))):
                        return {**status, 'status': 'INCOMPLETE', 'semanticReview': 'REVISE',
                                'issues': [issue('DOCUMENT_SEMANTIC_ERRORS', revision['instruction'], **revision)]}
                    delivery = self.service.turn.state.get('delivery', {})
                    result = {**status, 'status': 'PARTIAL', 'semanticReview': metadata['semanticReview'],
                              'reportDelivery': metadata, 'issues': [],
                              'answer': review_summary(metadata) + '\n\n' + delivery.get('markdown', '')}
                    self.service.turn.state['hostCloseout'] = result
                    return result
            if saved_artifact.get('hostSummary'):
                return {**status, 'status': 'PARTIAL',
                        'semanticReview': saved_artifact['hostSummary'].get('semanticReview', 'NOT_REVIEWED'), 'issues': []}
        if status['status'] == 'DIRECT':
            try:
                artifact = query_evidence(turn)
            except AnalysisError as exc:
                return {**status, 'status': 'INCOMPLETE', 'semanticReview': 'UNAVAILABLE',
                        'issues': [issue(exc.code, str(exc))], 'recoveryAction': 'REVIEW_SAVED_EVIDENCE'}
            if artifact is None:
                return status
            if artifact.get('missingFollowupAmount'):
                return {**status, 'status':'INCOMPLETE', 'issues':[issue('FOLLOWUP_SOURCE_MISMATCH',
                    '已有回执属于上一口径。请用本轮确认的指标、机构、时期和情景向应用重新取数。')]}
            from .forecast_delivery import closing_calendar, monthly_advice_requested, verify_closing_sources
            if closing_calendar(turn.state):
                try:
                    verify_closing_sources(turn.state, {'facts':[f for s in artifact.get('sources', ()) for f in s.get('facts', ())]})
                except AnalysisError as error:
                    return {**status, 'status':'INCOMPLETE', 'issues':[issue(error.code, str(error), **error.details)]}
            from .query_empty_result import empty_query_answer
            empty = empty_query_answer(artifact)
            if empty:
                if monthly_advice_requested(turn.state):
                    return {**status, 'status':'INCOMPLETE', 'issues':[issue('MONTHLY_ADVICE_PENDING',
                        '来源表已查完。请沿用已确认的额度、结账金额或用户指定的依据给出分月建议，并区分表内值和建议数。')]}
                from .review_control import progress
                progress(turn, lambda saved: saved.update(closeout=empty))
                turn.state['hostCloseout'] = empty
                return {key: value for key, value in empty.items() if key != 'answer'}
            from .query_result_evidence import focused_review_context
            focus_context = focused_review_context(turn, artifact)
            if focus_context:
                artifact['focusComparison'] = focus_context
            reviewer, prompt = self.query_reviewer, QUERY_REVIEW_PROMPT
            from .models import json_values
            evidence_key = digest(json_values(artifact))
        else:
            artifact = self.service.store.get_analysis(self.service.owner, status['analysisRef'])
            reviewer, prompt = self.answer_reviewer, REVIEW_PROMPT
            evidence_key = status['analysisRef']
        answer = candidate_text(agent)
        from .condition_context import review_system_scope
        key = digest([evidence_key, answer, prompt, turn.state.get('followupContext'),
                      turn.state.get('inheritedScope'), turn.state.get('queryIntent'),
                      review_system_scope(turn.state),
                      self.service.review_budget.identity()])
        cached = next((r for r in turn.state['reviews'] if r['key'] == key), None)
        if cached is None:
            try:
                # 暂时不可用只重试原审查材料，不让执行模型重查业务数据或重写候选。
                verdict = await reviewer(agent, turn, artifact, answer)
                from jsonschema import validate
                from .turn_completion import REVIEW_SUMMARY_SCHEMA
                validate(verdict, REVIEW_SUMMARY_SCHEMA)
                cached = {'key': key, 'analysisRef': status.get('analysisRef'), 'issues': verdict['issues'],
                          'coverage': verdict.get('coverage', [])}
                if verdict.get('rankedDelivery') == 'SOURCE_TABLES' and status['status'] == 'DIRECT':
                    cached['rankedDelivery'] = 'SOURCE_TABLES'
                turn.state['reviews'] = [*turn.state['reviews'][-7:], cached]
            except asyncio.CancelledError:
                raise
            except AnalysisError as exc:
                if status['status'] == 'DIRECT' and exc.code in ('ANALYSIS_RETRY_LIMIT', 'REVIEW_CAPACITY', 'REVIEW_UNAVAILABLE'):
                    return await self._direct_closeout(agent, artifact, exc.code)
                if status['status'] != 'DIRECT' and exc.code in ('ANALYSIS_RETRY_LIMIT', 'REVIEW_CAPACITY', 'REVIEW_UNAVAILABLE'):
                    await self._closeout(exc.code, agent)
                    return {key: value for key, value in turn.state['hostCloseout'].items() if key != 'answer'}
                return {**status, 'status': 'INCOMPLETE', 'semanticReview': 'UNAVAILABLE',
                        'issues': [issue(exc.code, str(exc))], 'recoveryAction': 'REVIEW_SAVED_EVIDENCE'}
            except Exception as exc:
                # A failed review never becomes a successful or cached verdict.
                if status['status'] != 'DIRECT':
                    await self._closeout('REVIEW_UNAVAILABLE', agent)
                    return {key: value for key, value in turn.state['hostCloseout'].items() if key != 'answer'}
                return await self._direct_closeout(agent, artifact, 'REVIEW_UNAVAILABLE')
        if cached['issues']:
            return {**status, 'status': 'INCOMPLETE', 'semanticReview': 'REVISE', 'issues': cached['issues']}
        if status['status'] == 'DIRECT' and cached.get('rankedDelivery') == 'SOURCE_TABLES':
            from .review_materials import ranked_list_source
            source = ranked_list_source(artifact)
            if source:
                from .review_control import progress
                closeout = {**status, 'semanticReview': 'PASS', 'deliveryStatus': 'SOURCE_TABLES',
                           'answer': source['source']['businessTableView']['markdown'],
                           'deliveredCaptureRefs': [source['captureRef']]}
                progress(turn, lambda saved: saved.update(closeout=closeout))
                turn.state['hostCloseout'] = closeout
                return {key: value for key, value in closeout.items() if key != 'answer'}
        checked = {**status, 'semanticReview': 'PASS', 'reviewCoverage': cached.get('coverage', [])}
        if status['status'] != 'DIRECT':
            return checked
        from .report_markdown import format_query_markdown
        displayed = answer
        delivery = {}
        if (turn.state.get('queryCaptureRefs')
                and not (turn.state.get('queryTargets') or turn.state.get('objectives'))):
            from .direct_query_delivery import source_answer
            from .review_materials import ranked_list_source
            # A ranked candidate can intentionally contain only the requested places.
            tables = None if ranked_list_source(artifact) else await asyncio.to_thread(
                source_answer, turn, at_reply_end=True, reviewed_answer=answer)
            if tables:
                displayed = tables['answer']
                if not tables['emptyStatus'] and answer.strip():
                    commentary = tables.get('reviewedAnswer', answer).strip()
                    displayed = commentary if displayed.strip() in commentary else displayed + '\n\n' + commentary
                delivery = {'deliveredCaptureRefs': tables['refs'],
                            'deliveryStatus': tables['emptyStatus'] or 'SOURCE_WITH_REVIEWED_ANSWER'}
        from .forecast_delivery import reviewed_forecast_wording
        clarified = reviewed_forecast_wording(displayed, turn.state.get('closingForecast'))
        if clarified != displayed:
            displayed = clarified
            if not delivery:
                delivery = {'deliveryStatus': 'SOURCE_WITH_REVIEWED_ANSWER',
                            'deliveredCaptureRefs': list(turn.state['closingForecast']['sourceRefs'])}
        if not delivery:
            if candidate_events:
                await asyncio.to_thread(_format_query_events, candidate_events, artifact)
            return checked
        displayed = await asyncio.to_thread(format_query_markdown, displayed, artifact)
        from .review_control import progress
        closeout = {**checked, **delivery, 'answer': displayed}
        progress(turn, lambda saved: saved.update(closeout=closeout))
        turn.state['hostCloseout'] = closeout
        return {key: value for key, value in closeout.items() if key != 'answer'}

    async def _direct_closeout(self, agent, evidence, reason):
        """Keep the exact current answer when only review availability failed.

        Known substantive errors still use the source-only closeout. A timeout
        is not evidence that the current calculation is wrong, and must not
        force another computation or silently replace its completed answer.
        """
        from .model_closeout import model_closeout
        from .report_markdown import format_query_markdown
        from .review_control import progress
        turn = self.service.turn
        answer = (candidate_text(agent)
                  if reason in ('REVIEW_CAPACITY', 'REVIEW_UNAVAILABLE') else '')
        findings = [item for review in turn.state.get('reviews', []) for item in review.get('issues', [])]
        if (reason in ('REVIEW_CAPACITY', 'REVIEW_UNAVAILABLE') and answer.strip()
                and not findings and not turn.state.get('backgroundEvidenceErrors')):
            displayed = await asyncio.to_thread(format_query_markdown, answer, evidence)
            status = {'status': 'PARTIAL', 'semanticReview': 'UNAVAILABLE',
                      'deliveryStatus': 'CURRENT_UNREVIEWED', 'reason': reason, 'issues': [],
                      'candidateDigest': digest(answer),
                      'answer': '以下保留本次已完成的答复。独立审核尚未完成，其中的计算与分析结论仍待核对。\n\n' + displayed}
            progress(turn, lambda saved: saved.update(closeout=status))
            turn.state['hostCloseout'] = status
            return {key: value for key, value in status.items() if key != 'answer'}
        try:
            status = await model_closeout(agent, turn, reason, evidence=evidence)
        except AnalysisError as error:
            status = {'status': 'INCOMPLETE', 'semanticReview': 'NOT_REVIEWED',
                      'reason': error.code, 'issues': [error.as_dict()],
                      'answer': str(error)}
        if status.get('answer'):
            status['answer'] = await asyncio.to_thread(format_query_markdown, status['answer'], evidence)
        progress(turn, lambda saved: saved.update(closeout=status))
        turn.state['hostCloseout'] = status
        return {key: value for key, value in status.items() if key != 'answer'}

    def _observe_background_completion(self, source_text):
        """在续跑实例中登记后台回执，不依赖已结束实例的内存状态。"""
        try:
            source = json.loads(source_text or 'null')
        except (TypeError, ValueError):
            return
        if isinstance(source, dict) and source.get('label') == 'tool_output':
            self.service.turn.observe_background(source)

    def _waiting_for_publication(self, agent):
        """工作项已齐备且只剩发布检查时由宿主等待；取数或其他独立任务仍可继续。"""
        from .review_control import progress
        pending = agent.state.middle_context.get('background_tools_v1', {})
        if not pending or any(item.get('tool') != 'AnalysisPublish' for item in pending.values()):
            return False
        turn = self.service.turn
        calls = turn.state.get('publicationCalls', {})
        checkpoints = progress(turn).get('publicationWaits', {})
        return all(checkpoints.get(calls.get(call_id), {}).get('workReady') is True for call_id in pending)

    def _verified_source_summary(self, reason):
        from .fact_closeout import summarize
        from .model_closeout import closeout_material, current_sources_on_timeout
        turn = self.service.turn
        timeout = {}
        try:
            current = current_sources_on_timeout(turn) if reason == 'BLOCKED' else None
            if current is not None:
                message = '预算服务取数超时，本轮所需的数据尚未取齐。'
                window = turn.state.get('allocationHistory') or {}
                if window.get('quotaYear'):
                    message += f'本次未能完成 {window["quotaYear"]} 年的月度预算方案。'
                timeout = {'deliveryStatus': 'SOURCE_TIMEOUT', 'answer': message}
            evidence = query_evidence(turn) or {}
            if timeout:
                evidence = {'sources': [s for s in evidence.get('sources', []) if s.get('captureRef') in current]}
            material = closeout_material(turn, evidence=evidence)
        except AnalysisError:
            return timeout
        if not material.get('facts'):
            return timeout
        result = summarize(material, reason)
        if timeout:
            result['answer'] = timeout['answer'] + '\n\n' + result['answer']
        return result

    async def _register_reviewed_export(self):
        """Finish the normal REPORT export for an explicitly reviewed, frozen document."""
        from .report_review import current_delivery
        from .review_control import progress
        turn = self.service.turn
        state = turn.state
        ref = state.get('analysisRef')
        if (state.get('mode') != 'REPORT' or not ref or not state.get('adoptedReportRef')
                or not (state.get('delivery') or {}).get('registered') or state.get('backgroundEvidenceErrors')
                or turn.registered_export(ref) or state.get('reviewExportFailed') == ref):
            return
        saved = progress(turn)
        adopted = state['adoptedReportRef']
        base = ref
        parents = saved.get('presentationRevisionRefs', {})
        visited = set()
        while base != adopted and base in parents and base not in visited:
            visited.add(base)
            base = parents[base]
        if base != adopted or not turn.current_review_resume(adopted):
            return
        artifact = self.service.store.get_analysis(self.service.owner, ref)
        document = artifact.get('freeDocument') or {}
        delivered = artifact.get('reportDelivery') or {}
        if (not document or artifact.get('publicationState') != 'PUBLISHED'
                or delivered.get('contentDigest') != document.get('contentDigest')
                or current_delivery(self.service.store, self.service.owner, delivered).get('semanticReview') != 'PASS'):
            return
        issues = turn.check().get('issues', [])
        if {issue['code'] for issue in issues} != {'REPORT_NOT_DELIVERED'}:
            return
        try:
            report = await self.service.render_report(ref, 'review-export-' + digest([state['turnKey'], ref]))
        except AnalysisError as error:
            state['reviewExportFailed'] = ref
            state['reviewExportIssue'] = error.as_dict()
        else:
            state['report'] = report

    def _approved_delivery(self, status=None, *, seal=False):
        """直接交付当前已审查页面，避免另写一遍表格和结论再审查。"""
        turn = self.service.turn
        if (turn.state.get('deliveryMode') != 'DOCUMENT'
                or not turn.state.get('analysisRef') or turn.state.get('backgroundEvidenceErrors')):
            return None
        mode = turn.state.get('mode')
        delivery = (turn.registered_export(turn.state['analysisRef'])
                    or turn.state.get('report' if mode == 'REPORT' else 'delivery') or {})
        if not delivery.get('registered') or not delivery.get('markdown'):
            return None
        if status is None:
            status = turn.check()
        if status['status'] not in ('READY', 'PARTIAL'):
            return None
        artifact = self.service.store.get_analysis(self.service.owner, status['analysisRef'])
        if (artifact['publicationState'] != 'PUBLISHED' or artifact.get('hostSummary')
                or not (artifact.get('freeDocument') or artifact.get('claims'))):
            return None
        from .review_control import progress
        resumed = progress(turn).get('resumedReportRefs', {})
        receipt = resumed.get(artifact['analysisRef'])
        saved_delivery = artifact.get('reportDelivery', {})
        exact_resume = (receipt and receipt.get('reviewRef') == saved_delivery.get('reviewRef')
                        and receipt.get('contentDigest') == saved_delivery.get('contentDigest'))
        # A reviewed presentation-only revision carries its own frozen review. Do not force a
        # second semantic cache entry or turn advisory observations into delivery failures.
        from .report_review import request_identity, review_policy_identity
        from .turn_completion import REVIEW_PROMPT
        review_ref = saved_delivery.get('reviewRef')
        review = (self.service.store.get_report_review(self.service.owner, review_ref) or {}) if review_ref else {}
        same_turn_review = (review.get('status') == 'PASS' and review.get('requestIdentity') == request_identity(turn)
                            and review.get('analysisRef') == artifact['analysisRef']
                            and review_ref == review.get('reviewRef')
                            and review_policy_identity(review) == [digest(REVIEW_PROMPT), self.service.review_budget.semantic_identity()]
                            and saved_delivery.get('contentDigest') == (artifact.get('freeDocument') or {}).get('contentDigest')
                            and saved_delivery.get('programChecks') == 'PASS')
        if not exact_resume and not same_turn_review:
            from .turn_completion import document_review
            _, reviewed = document_review(turn, artifact)
            if reviewed is None or any(item.get('severity') != 'ADVISORY' for item in reviewed['issues']):
                return None
        from .render_evidence import conclusion_excerpt
        parts = [artifact.get('partialReason')]
        prior_refs = [*resumed, turn.state.get('adoptedReportRef')]
        if saved_delivery and any(ref and ref.partition(':')[0] == artifact['analysisRef'].partition(':')[0] for ref in prior_refs):
            from .report_review import current_delivery, review_summary
            metadata = current_delivery(self.service.store, self.service.owner, saved_delivery)
            from .report_review import document_revision
            if document_revision(self.service, artifact, metadata):
                return None
            if exact_resume and receipt.get('action') == 'RECHECK' and metadata.get('semanticReview') == 'REVISE':
                return None
            if metadata['semanticReview'] == 'PASS':
                parts.insert(0, conclusion_excerpt(artifact))
            summary = review_summary(metadata)
            if exact_resume and receipt.get('action') == 'VIEW':
                summary = '以下是原报告已保存的审核结论。' + summary
            parts.append(summary)
            answer = '\n\n'.join(filter(None, [*parts, delivery['markdown']]))
            turn.state['hostCloseout'] = {**status, 'answer': answer, 'issues': [],
                'status': status['status'] if metadata['semanticReview'] == 'PASS' else 'PARTIAL',
                'semanticReview': metadata['semanticReview'], 'reportDelivery': metadata}
            return answer
        answer = '\n\n'.join(filter(None, [conclusion_excerpt(artifact), *parts, delivery['markdown']]))
        if seal and same_turn_review and saved_delivery.get('contentDigest'):
            # Only the host-generated excerpt and registered link are covered by this immutable document review.
            from .report_review import current_delivery
            metadata = current_delivery(self.service.store, self.service.owner, saved_delivery)
            if metadata['semanticReview'] == 'PASS':
                turn.state['hostCloseout'] = {**status, 'answer': answer, 'issues': [],
                    'semanticReview': 'PASS', 'reportDelivery': metadata}
        return answer

    async def on_prepare_model_input(self, agent, input_kwargs):
        from .model_materials import current_turn_input
        turn = self.service.turn
        if turn is None:
            return input_kwargs
        names = getattr(self, 'budget_tool_names', None)
        if names and 'execute_budget_query' in names.values():
            turn.state['availableCatalogNames'] = [tool.get('function', tool)['name'] for tool in (input_kwargs.get('tools') or [])]
            turn.state['fullBudgetCatalogOffered'] = bool(turn.state.get('expandedToolCatalog'))
        return current_turn_input(turn.state, input_kwargs, names)

    async def on_model_call(self, agent, input_kwargs, next_handler):
        turn = self.service.turn
        if turn is not None and input_kwargs.get('messages'):
            from .model_materials import project_context
            from .timing import record_timing
            messages, estimate = project_context(self.service, input_kwargs['messages'],
                                                 input_kwargs.get('tools'), self.service.review_budget)
            input_kwargs = {**input_kwargs, 'messages': messages}
            record_timing(turn, 'modelInput', 0, **estimate)
            from agentscope._io_log import observe_request_sizes
            with observe_request_sizes(lambda sizes: record_timing(turn, 'providerInput', 0, **sizes)):
                return await next_handler(**input_kwargs)
        return await next_handler(**input_kwargs)

    async def on_reasoning(self, agent, input_kwargs, next_handler):
        started = perf_counter()
        from .query_contract import configure
        if agent is not None and getattr(agent, 'toolkit', None) is not None:
            self.budget_tool_names = await configure(agent.toolkit, self.capture.resource_ids)
        turn = self.service.turn
        if turn is not None:
            from .publication_recovery import recover_publications
            await recover_publications(agent, turn)
            turn.recover_background_evidence()
            if self._waiting_for_publication(agent):
                # 返回内部 WAITING，由消息队列在真实结果到达后恢复；不调用模型轮询。
                yield AssistantMsg(id=agent.state.reply_id, name=agent.name, content=[],
                                   usage=agent._get_reply_usage(), finished_reason=ReplyFinishedReason.COMPLETED)
                return
            if not agent.state.middle_context.get('background_tools_v1'):
                from .forecast_delivery import prepare_current_closing
                await prepare_current_closing(turn)
                from .direct_query_delivery import source_answer, deliver
                if turn.state.get('queryTargets') or (turn.state.get('mode') == 'DIRECT' and
                        (turn.state.get('materialQueryObjectives') or turn.state.get('forecastFollowup'))):
                    await self.service.authorize()
                    result = await asyncio.to_thread(source_answer, turn)
                    if result is not None:
                        async for event in deliver(turn, agent, result):
                            yield event
                        return
                await self._register_reviewed_export()
                answer = ((turn.state.get('hostCloseout') or {}).get('answer')
                          or self._checked_closing_closeout('VERIFIED_SOURCES')
                          or self._empty_scenario_analysis() or self._approved_delivery(seal=True))
                if answer is not None:
                    block = TextBlock(text=answer)
                    yield TextBlockStartEvent(reply_id=agent.state.reply_id, block_id=block.id)
                    yield TextBlockDeltaEvent(reply_id=agent.state.reply_id, block_id=block.id, delta=answer)
                    yield TextBlockEndEvent(reply_id=agent.state.reply_id, block_id=block.id)
                    agent._save_to_context([block], None)
                    yield AssistantMsg(id=agent.state.reply_id, name=agent.name, content=[block],
                                       usage=agent._get_reply_usage(), finished_reason=ReplyFinishedReason.COMPLETED)
                    return
            from .review_control import closeout_reason
            reason = closeout_reason(turn)
            if reason and not agent.state.middle_context.get('background_tools_v1'):
                answer = await self._closeout(reason, agent)
                block = TextBlock(text=answer)
                yield TextBlockStartEvent(reply_id=agent.state.reply_id, block_id=block.id)
                yield TextBlockDeltaEvent(reply_id=agent.state.reply_id, block_id=block.id, delta=answer)
                yield TextBlockEndEvent(reply_id=agent.state.reply_id, block_id=block.id)
                agent._save_to_context([block], None)
                yield AssistantMsg(id=agent.state.reply_id, name=agent.name, content=[block],
                                   usage=agent._get_reply_usage(), finished_reason=ReplyFinishedReason.COMPLETED)
                return
        if turn is not None and not turn.state.get('mode'):
            if not turn.state.get('declarationHint'):
                from .task_contract import DIRECT_QUERY_DECLARATION
                agent.state.append_context(agent.name, [HintBlock(hint=(
                    f'先调用 AnalysisTask 声明任务。{DIRECT_QUERY_DECLARATION}'
                    '分析先辨明对象：具体数值的数据构成，或不同口径之间的取值比较。复合问题先取得足以判断的数据，再决定是否追加具体对象。多个用途分别声明 objectives。'))])
                turn.state['declarationHint'] = True
            # Filtering with auto also works for providers that reject a named
            # forced tool while reasoning is enabled. The end guard still
            # rejects a text-only reply without a declaration.
            input_kwargs = {**input_kwargs, 'tool_choice': ToolChoice(mode='auto', tools=['AnalysisTask'])}
        model_started = perf_counter()
        first_event_ms, first_delta_ms, error_code = None, None, None
        from uuid import uuid4
        model_call_id = uuid4().hex
        if turn is not None:
            from .timing import timing_event
            timing_event(turn, 'mainModel', 0, kind='MODEL_TOTAL', status='STARTED',
                         modelCallId=model_call_id, replyId=agent.state.reply_id)
        try:
            async for event in next_handler(**input_kwargs):
                now_ms = (perf_counter() - model_started) * 1000
                if first_event_ms is None:
                    first_event_ms = round(now_ms, 2)
                if first_delta_ms is None and type(event).__name__.endswith('DeltaEvent'):
                    first_delta_ms = round(now_ms, 2)
                yield event
        except BaseException as error:
            error_code = type(error).__name__
            raise
        finally:
            if turn is not None:
                from .review_control import progress
                from .timing import timing_event, append_timing
                elapsed_ms = (perf_counter() - started) * 1000
                model_ms = (perf_counter() - model_started) * 1000
                timing = timing_event(turn, 'mainModel', elapsed_ms, kind='MODEL_TOTAL',
                    modelCallId=model_call_id, replyId=agent.state.reply_id,
                    hostPreparationMs=round((model_started-started)*1000, 2),
                    modelElapsedMs=round(model_ms, 2), firstEventMs=first_event_ms,
                    firstDeltaMs=first_delta_ms,
                    streamTailMs=round(model_ms-first_delta_ms, 2) if first_delta_ms is not None else None,
                    contextMessageCount=len(agent.state.context), errorCode=error_code,
                    status='FAILED' if error_code else 'COMPLETED')
                def record_reasoning(saved):
                    append_timing(saved, timing)
                    stats = saved.setdefault('reasoning', {'calls': 0, 'elapsedMs': 0})
                    stats['calls'] += 1
                    stats['elapsedMs'] = round(stats['elapsedMs'] + elapsed_ms, 2)
                saved = progress(turn, record_reasoning)
                turn.state['reasoningPerformance'] = saved['reasoning']

    def _empty_scenario_analysis(self):
        """Finish a proven empty fallback before another model call can change its scenario."""
        turn = self.service.turn
        # An empty historical series is a valid input to monthly planning. The
        # annual quota and the requested recommendation still need to be delivered.
        from .forecast_delivery import closing_calendar, monthly_advice_requested
        if (turn.state.get('mode') not in ('ANALYSIS', 'REPORT') or turn.state.get('allocationHistory')
                or monthly_advice_requested(turn.state) or closing_calendar(turn.state)
                or turn.state.get('analysisRef')
                or turn.state.get('backgroundEvidenceErrors')):
            return None
        if turn.state.get('hostCloseout'):
            return turn.state['hostCloseout'].get('answer')
        from .query_empty_result import empty_scenario_analysis_answer
        try:
            current = turn
            inherited = not turn.state.get('queryCaptureRefs')
            if inherited:
                from .dimension_scopes import changed_fields
                if (turn.state.get('followupContext', {}).get('mode', 'CONTINUE') != 'CONTINUE'
                        or changed_fields(turn.state) & {'task', 'period', 'formExecutionYear', 'scenario', 'population', 'metric', 'grouping', 'referencePopulation'}
                        or turn.state.get('followupContext', {}).get('changedDimensions')):
                    return None
                from .conversation_context import evidence_turn
                current = evidence_turn(turn)
            # An earlier rejected draft is audit history, not a second unresolved data
            # result after a complete request for the same user question succeeded.
            # Keep partial/running executions and every valid fact; never erase receipts.
            refs = []
            for ref in current.state.get('queryCaptureRefs', []):
                capture = turn.service.store.get_capture(turn.service.owner, ref)
                adapter = turn.service.sources.for_capture(capture)
                if capture.get('originalToolName') == 'execute_budget_query':
                    receipt = adapter.raw_receipt(capture['response'])
                    if receipt.get('status') == 'FAILED' and capture.get('request', {}).get('question') == turn.state.get('request'):
                        continue
                    data = receipt.get('data') or {}
                    if (receipt.get('status') != 'SUCCEEDED' or data.get('complete') is not True
                            or data.get('failureSummary', {}).get('outcome') != 'NO_DATA'):
                        return None  # Avoid rebuilding large ordinary analysis evidence on every model turn.
                    refs.append(ref)
                elif adapter.is_data(capture):
                    return None
            if not refs:
                return None
            from types import SimpleNamespace
            current = SimpleNamespace(service=turn.service, state={**current.state, 'queryCaptureRefs': refs})
            result = empty_scenario_analysis_answer(query_evidence(current))
        except AnalysisError:
            return None  # An unverified receipt is not evidence of missing business data.
        if result is None:
            return None
        from .review_control import progress
        progress(turn, lambda saved: saved.update(closeout=result))
        turn.state['hostCloseout'] = result
        return result['answer']

    def _checked_closing_closeout(self, reason):
        from .forecast_delivery import verified_closing_summary
        from .review_control import progress
        turn = self.service.turn
        if reason == 'VERIFIED_SOURCES' and (turn.state.get('analysisRef') or turn.state.get('mode') != 'DIRECT'):
            return
        if (reason not in ('VERIFIED_SOURCES', 'ITERATION_LIMIT', 'REPAIR_LIMIT', 'REPAIR_TIME_LIMIT', 'REVIEW_LIMIT', 'ANALYSIS_RETRY_LIMIT')
                or turn.state.get('hostCloseout') or turn.state.get('delivery', {}).get('registered')):
            return
        result = verified_closing_summary(turn.state)
        if result:
            result['reason'] = reason
            progress(turn, lambda state: state.update(closeout=result))
            turn.state['hostCloseout'] = result
            turn.state['deliveredClosingForecast'] = turn.state.get('forecastFollowup') or turn.state['closingForecast']
            return result['answer']

    async def _closeout(self, reason, agent=None):
        """宿主完成有限补做后的交付，不再请求模型决定是否继续循环。"""
        from .review_control import progress, request_closeout
        turn = self.service.turn
        turn.recover_background_evidence()
        request_closeout(turn, reason)
        saved = progress(turn)
        previous = saved.get('closeout')
        if previous:
            turn.state['hostCloseout'] = previous
            return previous['answer']
        recovered = self._checked_closing_closeout(reason)
        if recovered:
            return recovered
        try:
            if not turn.state.get('analysisRef'):
                await self._direct_closeout(agent, query_evidence(turn), reason)
                return turn.state['hostCloseout']['answer']
            checked = turn.check()
            if checked['status'] not in ('READY', 'PARTIAL') and turn.state.get('analysisRef'):
                # 最后一次预览可能刚刚通过，而时限已到。先完成这次确定性的
                # 登记，避免把已经可交付的完整页面误降级为数据摘要。
                try:
                    confirmed = await self.service.publish_reviewed_preview(turn.state['analysisRef'])
                    if confirmed is None:
                        confirmed = await self.service.publish_available_report(turn.state['analysisRef'], reason)
                except (AnalysisError, OSError) as error:
                    failure = error.as_dict() if isinstance(error, AnalysisError) else issue(
                        'DELIVERY_UNAVAILABLE', '已核对页面暂未完成登记。')
                    progress(turn, lambda state: state.update(previewConfirmationFailure=failure))
                    confirmed = None
                if confirmed is not None:
                    call = ToolCallBlock(id='closeout-confirm-' + turn.state['turnKey'],
                                         name='AnalysisPublish', input='{}')
                    response = ToolResponse(id=call.id, content=[TextBlock(text=json.dumps(confirmed, ensure_ascii=False))])
                    turn.record_tool_result(call, response, turn.start_tool(), 0)
                    turn.observe(call, response)
                    checked = turn.check()
            restored = False
            if checked['status'] not in ('READY', 'PARTIAL'):
                restored = turn.restore_deliverable()
                if restored:
                    checked = turn.check()
            saved = progress(turn)  # A final confirmation may have updated the review verdict.
            if checked['status'] in ('READY', 'PARTIAL') and (restored or not saved.get('lastReviewBlocked') or
                    self.service.store.get_analysis(self.service.owner, checked['analysisRef']).get('reportDelivery', {}).get('mode') in ('PENDING_REVIEW', 'REQUIRES_REVISION')):
                delivery = turn.state.get('delivery', {})
                artifact = self.service.store.get_analysis(self.service.owner, checked['analysisRef'])
                # 复用页面只沿用精确匹配的已核对状态；展示故障不伪装成审查服务故障。
                from .closeout_content import preview_review_status
                status = {**checked, 'semanticReview': artifact.get('hostSummary', {}).get('semanticReview')
                          or preview_review_status(self.service, artifact, reason)}
            else:
                if not turn.state.get('analysisRef'):
                    raise AnalysisError('NO_AVAILABLE_FACTS', '当前尚未取得可交付的分析数据。')
                from .closeout_content import reviewed_preview
                artifact = self.service.store.get_analysis(self.service.owner, turn.state['analysisRef'])
                if reviewed_preview(self.service, artifact) is None:
                    from .model_closeout import model_closeout
                    artifact = await self.service.ensure_verification(artifact)
                    artifact = self.service._with_captured_verification(artifact)
                    if artifact.get('receiptVerification') == 'INVALID' or self.service._built(artifact)['verificationTaskCount']:
                        raise AnalysisError('EVIDENCE_UNVERIFIED', '现有分析的来源尚未完成核验，已保存资料，不能据此生成确定结论。')
                    status = await model_closeout(agent, turn, reason, artifact=artifact)
                    progress(turn, lambda saved: saved.update(closeout=status))
                    turn.state['hostCloseout'] = status
                    return status['answer']
                result = await self.service.publish_available_facts(turn.state['analysisRef'], reason)
                sequence = turn.start_tool()
                call = ToolCallBlock(id='closeout-' + turn.state['turnKey'], name='AnalysisPublish', input='{}')
                response = ToolResponse(id=call.id, content=[TextBlock(text=json.dumps(result, ensure_ascii=False))])
                turn.record_tool_result(call, response, sequence, 0)
                turn.state['buildRefs'].append(result['analysisRef'])
                turn.observe(call, response)
                delivery = result['delivery']
                artifact = self.service.store.get_analysis(self.service.owner, result['analysisRef'])
                status = {'status': 'PARTIAL', 'analysisRef': result['analysisRef'],
                          'semanticReview': artifact['hostSummary'].get('semanticReview', 'NOT_REVIEWED'), 'issues': []}
            if not delivery.get('registered') or not delivery.get('markdown'):
                raise AnalysisError('DELIVERY_NOT_REGISTERED', '已生成的数据页面尚未完成交付登记。')
            prefix = '已保留本次分析结果。' if status['status'] == 'READY' else '已整理本次查得的数据，进一步的分析解释尚未完成。'
            if artifact.get('reportDelivery'):
                from .report_review import review_summary, current_delivery
                metadata = current_delivery(self.service.store, self.service.owner, artifact['reportDelivery'])
                status['reportDelivery'] = metadata
                if metadata['semanticReview'] != 'NOT_REVIEWED':
                    prefix = review_summary(metadata)
                    status['semanticReview'] = metadata['semanticReview']
                elif status['semanticReview'] == 'UNAVAILABLE':
                    prefix = '已保留完整结果；本次内容审查未能完成，尚不能确认全部分析结论。'
            if artifact.get('partialReason') and (artifact.get('freeDocument') or
                    artifact.get('hostSummary', {}).get('content') == 'REVIEWED_ANALYSIS'):
                prefix += ' ' + artifact['partialReason']
            from .render_evidence import conclusion_excerpt
            excerpt = conclusion_excerpt(artifact) if status.get('semanticReview') == 'PASS' else ''
            status['answer'] = '\n\n'.join(filter(None, [excerpt, prefix, delivery['markdown']]))
        except (AnalysisError, OSError) as error:
            cause = error.as_dict() if isinstance(error, AnalysisError) else issue('DELIVERY_UNAVAILABLE', '交付文件暂不可读。')
            status = {'status': 'INCOMPLETE',
                      'semanticReview': 'UNAVAILABLE' if cause['code'] == 'REVIEW_UNAVAILABLE' else 'NOT_REVIEWED',
                      'issues': [cause], 'answer': '本次处理尚未完成：' + cause['message'] + ' 已取得的数据与草稿已保留。',
                      'reason': cause['code']}
        def save(state):
            state['closeout'] = status
        progress(turn, save)
        turn.state['hostCloseout'] = status
        return status['answer']

    async def _verify_sources(self, agent, turn, tasks):
        """只调用同一已授权连接的只读核验，沿用权限链并逐个持久化回执。"""
        for task in tasks:
            if task.get('toolName') != 'validate_evidence':
                continue
            capture = self.service.store.get_capture(self.service.owner, task['sourceCaptureRef'])
            arguments = {key: task[key] for key in ('contextId', 'querySessionId', 'executionId', 'evidenceIds', 'action')}
            _, error = await self._call_readonly_source(agent, turn, capture, 'validate_evidence',
                                                        {**arguments, 'contractVersion': '2.0'})
            if error:
                if error.get('code') == 'QUERY_SOURCE_NOT_CURRENT':
                    raise AnalysisError('EVIDENCE_VERIFICATION_FAILED', '预算服务已切换来源，当前草稿的取数回执无法在该来源核验。',
                                        {**error, 'nextAction': 'REBUILD_WITH_CURRENT_SOURCE',
                                         'repairHint': '从当前可用预算来源重新打开查询上下文，沿用已确认的指标、期间、机构和情景重新取数，取得新回执后重建并发布。'})
                raise AnalysisError('EVIDENCE_VERIFICATION_FAILED', '来源核验未完成，已完成的核验凭据保留。', error)

    async def _call_readonly_source(self, agent, turn, capture, tool_name, arguments, *, public_query=False, allocation_operand=False):
        """核验和材料准备共用真实工具、权限及捕获边界，将来源错误与已完成结果一起返回。"""
        from .actions import source_identity
        from agentscope.permission import PermissionBehavior
        available = await agent.toolkit._get_available_tools(agent.state.tool_context.activated_groups)
        candidates = []
        for registration in available.values():
            tool = registration.tool
            origin = leased_mcp_origin(tool, self.capture.resource_ids)
            if (origin and origin.get('originalToolName') == tool_name and source_identity(origin) == source_identity(capture)
                    and (readonly_capability(tool, origin, self.capture.sources)
                         or tool_name == 'get_context' and arguments.get('action') in ('discover', 'open', 'resolvePeriods'))):
                candidates.append(tool)
        if len(candidates) != 1:
            raise AnalysisError('VERIFICATION_TOOL_UNAVAILABLE' if tool_name == 'validate_evidence' else 'PREPARATION_TOOL_UNAVAILABLE',
                                '该连接没有唯一可用的已授权只读工具。', {'tool': tool_name})
        tool = candidates[0]
        call_id = 'host-read-' + digest([turn.state['turnKey'], source_identity(capture), tool_name, arguments])[:48]
        if not public_query and (tool_name != 'get_context' or arguments.get('action') == 'open'):
            arguments = {**arguments, 'requestId': call_id}
        call = ToolCallBlock(id=call_id, name=tool.name, input=json.dumps(arguments))
        decision = await agent._check_permission(call, tool, arguments)
        if decision.behavior != PermissionBehavior.ALLOW or decision.updated_input is not None and decision.updated_input != arguments:
            raise AnalysisError('VERIFICATION_PERMISSION_REQUIRED' if tool_name == 'validate_evidence' else 'PREPARATION_PERMISSION_REQUIRED',
                                '该来源读取需要按当前权限处理。', {'toolName': tool.name, 'arguments': arguments})
        sequence = turn.start_tool()
        started = perf_counter()
        async def execute(**kwargs):
            async for response in agent.toolkit.call_tool(kwargs['tool_call'], agent.state):
                yield response
        # 后台完成可以晚于下一次提问。内部读取固定在发起轮，不从可变的 service.turn 取身份。
        from copy import copy
        from .followup_scope import prepare_request
        capture_runtime = copy(self.capture)
        # This is a host-built, permission-checked native request. It may carry
        # execution proofs deliberately absent from the model-facing schema.
        capture_runtime.model_submission = public_query
        capture_runtime.turn_key_provider = lambda: turn.state['turnKey']
        capture_runtime.query_cache_provider = lambda: turn.state.setdefault('sourceQueryCache', {})
        condition_read = tool_name == 'execute_budget_query' and 'selected' in (arguments.get('conditionContext') or {})
        if condition_read or allocation_operand:
            # The host supplied an exact operand from the verified plan and current user window.
            # Reapplying the conversational default period would change that selection.
            capture_runtime.request_preparer = lambda origin, request: request
        else:
            capture_runtime.request_preparer = lambda origin, request: prepare_request(
                turn, origin, request, host_prepared=not public_query, comparison_read=public_query)
        async for event in capture_runtime.run(agent, {'tool_call': call}, execute):
            if isinstance(event, ToolResponse):
                if not condition_read:
                    # A calendar describes which periods exist. It supplies no business amounts.
                    if tool_name != 'get_context' or arguments.get('action') != 'resolvePeriods':
                        turn.observe(call, event)
                    turn.record_tool_result(call, event, sequence, (perf_counter() - started) * 1000)
                refs = list(dict.fromkeys([*event.metadata.get('analysisCaptureRefs', []), event.metadata.get('analysisCaptureRef')]))
                refs = [ref for ref in refs if ref]
                source_error = None
                if refs:
                    saved = self.service.store.get_capture(self.service.owner, refs[-1])
                    adapter = self.service.sources.for_capture(saved)
                    receipt = adapter.raw_receipt(saved['response'])
                    source_error = receipt.get('error')
                if event.state.value != 'success' and not source_error:
                    for block in event.content:
                        if getattr(block, 'type', None) == 'text':
                            try:
                                error = json.loads(block.text).get('error')
                                if isinstance(error, dict) and error.get('code'):
                                    source_error = error
                                    break
                            except (ValueError, AttributeError):
                                pass
                    source_error = source_error or {'code': 'SOURCE_READ_FAILED', 'message': '来源读取失败。'}
                return refs, source_error
        raise AnalysisError('SOURCE_RECEIPT_MISSING', '来源工具没有返回可核验的回执。')

    async def on_tool_attempt(self, agent, attempt):
        """执行前拒绝也进入统计，且后台/下一轮不能改变原调用的所属轮次。"""
        attempts = self.__dict__.setdefault('_attempt_turns', {})
        identity = attempt['attemptId']
        if attempt['event'] == 'START':
            attempts[identity] = self.service.turn
        else:
            turn = attempts.pop(identity, None)
            if turn is not None:
                turn.record_tool_attempt(attempt)

    async def on_check_permission(self, agent, input_kwargs, next_handler):
        decision = await next_handler(**input_kwargs)
        if self.service.actions.active_ref and str(decision.behavior).lower().split(".")[-1] == "deny":
            self.service.actions.finish("FAILED", "SOURCE_PERMISSION_DENIED")
        return decision

    async def on_acting(self, agent, input_kwargs, next_handler):
        from .execution_progress import phase
        call = input_kwargs['tool_call']
        turn = self.service.turn
        if turn and turn.state.get('fullBudgetCatalogOffered') and call.name != 'AnalysisTask':
            from .model_materials import remember_catalog_tool
            remember_catalog_tool(turn.state, call.name)
        stage = {'AnalysisPython': 'CALCULATING', 'AnalysisBuild': 'CALCULATING',
                 'AnalysisPublish': 'PUBLISHING'}.get(call.name)
        if stage is None and 'execute_budget_query' in call.name:
            stage = 'QUERYING'
        operation = await phase(turn, stage, 'RUNNING', toolName=call.name) if stage else None
        status = 'COMPLETE'
        try:
            async for event in self._on_acting(agent, input_kwargs, next_handler):
                if isinstance(event, ToolResponse) and event.state.value == 'error': status = 'FAILED'
                yield event
        except BaseException:
            status = 'FAILED'
            raise
        finally:
            if operation:
                await phase(turn, stage, status, operation_id=operation)

    async def _on_acting(self, agent, input_kwargs, next_handler):
        # 后台工具返回时服务可能已进入下一次提问，登记到发起调用的轮次。
        turn = self.service.turn
        started = perf_counter()
        sequence = turn.start_tool() if turn is not None else 0
        call = input_kwargs['tool_call']
        if turn is not None and call.name == 'AnalysisPublish':
            try:
                request = json.loads(call.input)
                request_key = request.get('requestKey') if isinstance(request, dict) else None
                if isinstance(request_key, str):
                    turn.state.setdefault('publicationCalls', {})[call.id] = request_key
            except (ValueError, TypeError):
                pass  # 参数错误仍由工具按原契约返回，不影响其他独立工作。
        from .timing import tool_timing_context
        from .value_references import reference_context
        with tool_timing_context(call.id, call.name), reference_context(self.service, turn):
            async for event in self.capture.run(agent, input_kwargs, next_handler):
                additions = []
                if turn is not None:
                    if isinstance(event, ToolResponse):
                        turn.record_tool_result(call, event, sequence, (perf_counter() - started) * 1000)
                    turn.observe(call, event)
                    if (isinstance(event, ToolResponse) and event.metadata.get('targetDiscoveryRefs')
                            and self.service.turn is turn and self.service.budget_preparation.runner):
                        from .query_recovery import expand_targets
                        candidates_text = await expand_targets(turn, event.metadata['targetDiscoveryRefs'],
                                                               self.service.budget_preparation.runner)
                        if candidates_text:
                            additions.append(TextBlock(text='\n\n' + candidates_text))
                            event.metadata['context_projection_text'] = (event.metadata.get('context_projection_text', '')
                                                                         + '\n\n' + candidates_text)
                    if isinstance(event, ToolResponse) and event.state.value == 'success' and self.service.turn is turn:
                        reference = event.metadata.get('analysisCaptureRef')
                        if reference:
                            capture = self.service.store.get_capture(self.service.owner, reference)
                            if capture.get('originalToolName') == 'execute_budget_query':
                                from .source_views import directory
                                try:
                                    sources = directory(turn, limit=6)
                                    if sources['sources']:
                                        guidance = ('要分析新查询结果，先用 AnalysisTask.subjectSources 明确采用完整来源组，再 AnalysisBuild；'
                                                    '普通查询可直接答复，无需为采用来源增加步骤。')
                                        if (turn.state.get('mode') in ('ANALYSIS', 'REPORT') and not turn.state.get('adoptedInputs')
                                                and len(turn.state.get('objectives', [])) == 1
                                                and turn.state['objectives'][0]['capability'] == 'VALUES'):
                                            from .adapters.budget_batch import selectors, whole_metric_selection
                                            entries = selectors(capture)
                                            if len(entries) == 1 and len(entries[0]['columnNames']) > 1:
                                                option = whole_metric_selection(entries[0], turn.state['objectives'][0]['role'])
                                                if option:
                                                    guidance = ('本表全部返回指标和行可一次用于分析。若符合本题范围，AnalysisBuild 使用 '
                                                        + json.dumps({'captureRefs': [reference], 'selections': [option],
                                                                      'scope': {'label': '本次查询结果', 'selectionReason': '采用本表全部已返回指标和行'},
                                                                      'operations': []}, ensure_ascii=False, separators=(',', ':'))
                                                        + ' 并填写 requestKey。只分析部分成员或指标时采用相应来源子集。')
                                        additions.append(TextBlock(text='\n\n' + sources['markdown'] +
                                            '\n来源引用由宿主生成。本次查询不会替换已采用的分析输入。'
                                            + guidance))
                                except AnalysisError as error:
                                    event.metadata['sourceDirectoryError'] = error.as_dict()
                        if reference and turn.state.get('mode') in ('ANALYSIS', 'REPORT'):
                            capture = self.service.store.get_capture(self.service.owner, reference)
                            try:
                                submitted = json.loads(call.input) if isinstance(call.input, str) else call.input
                                role = submitted.get('materialRole') if isinstance(submitted, dict) else None
                                prepared = await self.service.budget_preparation.after_query(turn, capture, role)
                            except AnalysisError as error:
                                # 金额回执已持久化；保留真实结构错误，不能覆盖原生聚合的成功结果。
                                prepared = {'ready': 0, 'issues': [error.as_dict()]}
                            if prepared:
                                additions.append(TextBlock(text='\n\n' + json.dumps({'structurePreparation': prepared}, ensure_ascii=False)))
                if additions:
                    # ReceiptCapture has already emitted the bounded receipt chunk.
                    # Appending only to the final ToolResponse loses these additions
                    # from streamed/persisted tool messages used by the next model call.
                    event.content.extend(additions)
                    yield ToolChunk(content=[block.model_copy(deep=True) for block in additions],
                                    state=event.state, metadata=event.metadata.copy())
                yield event

    async def list_tools(self):
        result = [AnalysisTask(self.service), QueryResultRead(self.service), AnalysisBuild(self.service), AnalysisPython(self.service), AnalysisInspect(self.service), AnalysisPublish(self.service)]
        if self.service.actions_enabled:
            result.append(AnalysisFollowUp(self.service))
        if self.service.delivery is not None and self.service.delivery.allow_reports:
            result.append(AnalysisRenderReport(self.service))
        return result

    async def on_system_prompt(self, agent, current_prompt):
        prompt = current_prompt + """

统一结果宿主协议 v1：能力由宿主配置提供，Skill 指导适用方法。已登记适配器的完整工具响应自动保存；analysisMaterials 足够时直接使用，缺失字段按真实引用定向读取。读取分页与来源完整性分开。
每个真实用户轮用 AnalysisTask 登记目标及承接范围。普通查询、筛选、排序、简单统计直接答复；分析和构成查询首次使用 DOCUMENT 提供图形、解释与明细。仅展示原值无需形式化 workPlan；必要计算、构成及关系检查声明真实工作项，已有事项不能清空。模型选择方法，无固定业务检查清单。
来源已经排序直接复用；已有完整结果仅改顺序用 SortRecords，分析派生顺序用 SORT/DESCRIBE。现有能力足够时合并计算和读取；必要缺口才 AnalysisPython，声明 fallbackReason 与 purpose。
Python 使用 Build 返回的 inputSetRef；额外文件或纯网格通过 AnalysisTask(prepare_inputs) 冻结，不手拼大量输入引用。输入完整不要求全部参与求和，代码按本题选择，审核核对完整来源与实际筛选。表格行统一从 row.values[column.name] 读取，公式树保留原结构。
repairRef 已绑定修复目标，不重复填写 analysisRef。宿主交付当前成果及真实审核状态，不自动回退旧报告；已知错误必须标注影响，不能当作确定结论。最终业务确认读取结果与专项审核意见，不重复代码审核。
对象范围来自用户条件及真实来源字段，不凭名称或编号猜归属。PRIMARY、REFERENCE 与 STRUCTURE 按用途分开。总体查询覆盖总体，局部分析只补其目标和必要依赖；实际分组结果足够时不默认追加成员、公式或对照。来源完整性与必要凭据核验由宿主增量完成，不为登记重建。
FORMULA_CHECK 默认 LOCAL，明确逐层才 RECURSIVE。executionStatus 表示检查执行，sourceConsistency 表示一致性；预算来源已读取的空值按0参与公式运算、除以0返回0，来源原始值保持为空；按实际 MATCH/MISMATCH 说明结果。适用加减公式优先绑定公式 dataset 的 waterfall，在现有模板内绘图。未读依赖、查询错误、冲突和精度不足按具体诊断处理，不作为空值；其他未声明空值运算规则的来源仍可能返回 SOURCE_VALUE_MISSING。
数据准确、计算有依据、解释言之有理即可。合理推断及建议说明必要条件，不逐句另查证明唯一成因。只修有依据的数值、范围、口径、关键遗漏、编造事实或实质矛盾；措辞、标题和可选补充不阻断。审查意见不是来源事实，不改变原值迎合意见。
仅改展示使用现有 analysisRef 和编辑源，服务生成下一修订并复用事实计算；输入、范围、必要计算变化才 Build。已发布且 delivery.registered=true 时直接原样输出 delivery.markdown，状态有歧义才查 status，不重复整份结果。
"""
        prompt += '\n' + MONEY_UNIT_POLICY + '\n' + SUPPLEMENTAL_ANALYSIS_POLICY
        if self.service.delivery is not None and self.service.delivery.allow_reports:
            prompt += ('\n已启用报告能力：页面按 report-generation 复用已确认模板，以 bindings/datasets 绑定真实值。'
                       '综合报告覆盖用户明确选定的全部主题。普通报告页面登记即可交付；仅用户明确下载或导出时调用 AnalysisRenderReport，'
                       '复用同一冻结快照。导出失败单独说明，已发布页面仍有效，不重新查询计算。')
        if self.service.actions_enabled:
            prompt += '\n已启用行动追问能力：用户提供已登记行动引用时，按适用 Skill 调用 AnalysisFollowUp；方法和目标仍由本题决定。'
        # 只记录版本指纹与长度，不记录提示正文或来源凭据；重复模型轮次不重复输出。
        if not getattr(self, '_instruction_manifest_logged', False):
            from agentscope._logging import logger
            tool_contracts = [{'name': tool.name, 'description': tool.description, 'schema': tool.input_schema}
                              for tool in await self.list_tools()]
            logger.info('分析指令配置 %s', json.dumps({
                'profile': 'business-analysis-v2', 'agentId': self.service.owner.agent_id,
                'sessionId': self.service.owner.session_id, 'promptDigest': digest(prompt),
                'promptCharsThroughAnalysisMiddleware': len(prompt),
                'hostInstructionChars': len(prompt) - len(current_prompt),
                'toolSchemaDigest': digest(tool_contracts),
                'toolDescriptionChars': sum(len(tool['description']) for tool in tool_contracts),
                'toolSchemaChars': sum(len(json.dumps(tool['schema'], ensure_ascii=False)) for tool in tool_contracts),
                'skillVersions': self.service.skill_versions,
            }, ensure_ascii=False))
            self._instruction_manifest_logged = True
        return prompt

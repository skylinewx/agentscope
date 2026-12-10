"""Enforce the user-turn operation limits declared by the planner."""
from copy import deepcopy
from .models import AnalysisError


def install(state, policy):
    if policy is None:
        return
    if not isinstance(policy, dict) or set(policy) - {'sourceQueries', 'computations', 'userQuote'}:
        raise AnalysisError('INVALID_EXECUTION_POLICY', '执行限制使用 sourceQueries/computations 布尔值。')
    flags = {k: v for k, v in policy.items() if k != 'userQuote'}
    quote = policy.get('userQuote')
    if (any(type(value) is not bool for value in flags.values()) or
            quote is not None and (not isinstance(quote, str) or not quote.strip() or quote not in (state.get('request') or ''))):
        raise AnalysisError('INVALID_EXECUTION_POLICY', '操作开关使用布尔值；userQuote 填本轮明确限制操作的原话。')
    previous = state.get('executionPolicy', {})
    if any(previous.get(key) is False and value for key, value in flags.items()):
        raise AnalysisError('EXECUTION_POLICY_CONFLICT', '本轮已明确禁止的操作不能由后续计划自行放开；保留已有材料。')
    if state.get('mode') and not quote and any(not value and previous.get(key) is not False for key, value in flags.items()):
        raise AnalysisError('EXECUTION_POLICY_EVIDENCE_REQUIRED',
            '本轮计划已登记。中途新增禁止取数或计算的限制，需要用 executionPolicy.userQuote 引用用户的原话。'
            '需要继续取数、计算或只是优先使用已有材料时，省略 executionPolicy。当前操作权限保留。')
    state['executionPolicy'] = {**deepcopy(previous), **flags}


def require(turn, capability, operation):
    if turn is not None and turn.state.get('executionPolicy', {}).get(capability) is False:
        raise AnalysisError('EXECUTION_POLICY_BLOCKED',
                            '本轮仅使用已有材料：' + ('不重新取数。' if capability == 'sourceQueries' else '不重新计算。'),
                            {'operation': operation, 'capability': capability, 'requiresSourceQuery': False})


def record(turn, kind, reference, **details):
    if turn is not None:
        turn.state.setdefault('executionEvents', {})[kind + ':' + reference] = {
            'kind': kind, 'reference': reference, **deepcopy(details)}


def check_query(turn, origin, request):
    name = origin.get('originalToolName')
    if name == 'execute_budget_query' and (request.get('basis') or {}).get('kind') == 'FACTS' and request.get('purpose') == 'QUERY':
        return  # An immutable fact view never dispatches a budget query.
    if (name == 'get_context' and request.get('action') == 'resolvePeriods') or name in ('execute_budget_query', 'discover_query_targets') or (
            name == 'execute_semantic_plan' and any(step.get('operation') in
                ('FORM_VIEW_QUERY', 'CELL_VALUE_QUERY', 'BATCH_DATA_QUERY')
                for step in request.get('plan', {}).get('steps', []))):
        require(turn, 'sourceQueries', name)

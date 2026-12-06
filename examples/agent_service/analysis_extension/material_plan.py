"""One model-owned material plan; transport operations are derived by the host."""
from copy import deepcopy
import re

from .models import AnalysisError


ROLES = ('PRIMARY', 'REFERENCE', 'STRUCTURE')
KINDS = ('VALUES', 'FORMULAS')
DEFAULT = [{'role': 'PRIMARY', 'kinds': ['VALUES']}]


def normalize(value, previous=None):
    if value is None:
        return deepcopy(previous if previous is not None else DEFAULT)
    if not isinstance(value, list) or not 1 <= len(value) <= len(ROLES):
        raise AnalysisError('INVALID_MATERIAL_PLAN', 'materials 按用途声明 VALUES/FORMULAS，每种 role 只出现一次。')
    result, seen = [], set()
    for item in value:
        if not isinstance(item, dict) or set(item) != {'role', 'kinds'}:
            raise AnalysisError('INVALID_MATERIAL_PLAN', '每项材料需求只包含 role 和 kinds；对象通过 subjectSources/formulaSubjects 选择。')
        role, kinds = item['role'], item['kinds']
        if (role not in ROLES or role in seen or not isinstance(kinds, list) or not kinds
                or any(kind not in KINDS for kind in kinds) or len(kinds) != len(set(kinds))):
            raise AnalysisError('INVALID_MATERIAL_PLAN', '材料用途和种类必须有效且不重复。')
        seen.add(role)
        # Formula material includes its source values; there is no competing values switch.
        result.append({'role': role, 'kinds': [kind for kind in KINDS if kind in kinds or kind == 'VALUES']})
    return sorted(result, key=lambda item: ROLES.index(item['role']))


def needs_formulas(state, role=None):
    return any('FORMULAS' in item['kinds'] and (role is None or role == item['role'])
               for item in state.get('materials', DEFAULT))


def detailed_budget_comparison(mode, question, *, source_queries=True, allocation=False):
    if mode not in ('ANALYSIS', 'REPORT'):
        return False
    if re.search(r'(?:只(?:要|需|看|出|画)|仅(?:需|展示))[^，。！？]{0,6}(?:金额|数值|完成率|图)', question):
        return False
    # With no explicit objective, infer composition only from the requested explanation.
    # A change of organization, period or scenario does not change what evidence is needed.
    explanation = r'构成|组成|哪些?分项|哪些?项目|哪个环节|哪[里儿]|归因|成因|原因|为何|为什么|贡献|驱动因素|拆解|分解|钻取|下钻|预算(?:的)?完成(?:情况|程度)'
    # Identifying which item changed in a dated monthly plan uses the computed amounts.
    return bool(re.search(explanation, question) or not allocation and '哪一项' in question)


def budget_comparison_materials(plan, mode, question, *, source_queries=True, allocation=False):
    """Legacy declarations without per-object capabilities can request composition evidence."""
    if detailed_budget_comparison(mode, question, source_queries=source_queries, allocation=allocation):
        return [{**item, 'kinds': ['VALUES', 'FORMULAS']} if item['role'] in ('PRIMARY', 'REFERENCE') else item for item in plan]
    return plan


def query_purpose(state, request):
    """Filtering frozen facts precedes preparation of the selected facts only."""
    role = request.get('materialRole', 'PRIMARY')
    if role not in ROLES:
        raise AnalysisError('INVALID_MATERIAL_ROLE', '本次查询的 materialRole 必须是 PRIMARY、REFERENCE 或 STRUCTURE。')
    if (request.get('basis') or {}).get('kind') == 'FACTS' and (request.get('intentDraft') or {}).get('valueFilter'):
        return 'QUERY'
    # Unadopted discovery queries do not imply a new reference/primary selection.
    return 'PREPARE_MATERIALS' if needs_formulas(state, role) else 'QUERY'


def request_key(request):
    from .models import digest
    return digest({key: value for key, value in request.items() if key != 'requestId'})

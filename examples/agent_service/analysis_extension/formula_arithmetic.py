"""Source-owned arithmetic rules; raw facts are never rewritten for calculation."""
from decimal import Decimal

from .models import AnalysisError, decimal_value

BUDGET_FORMULA = 'BUDGET_NULL_ZERO_V1'


def default_yuan_operand(missing, labelled):
    """A yuan observation of the same physical measure establishes monetary semantics."""
    return (missing.get('unit') in (None, '') and missing.get('scale') in (None, '1', 1)
            and labelled.get('unit') == '元' and labelled.get('scale') in ('1', 1)
            and bool(labelled.get('modelCode')) and missing.get('modelCode') == labelled['modelCode']
            and bool(labelled.get('measureCode')) and missing.get('measureCode') == labelled['measureCode']
            and missing.get('dimensions', {}).get('MD_CURRENCY') == labelled.get('dimensions', {}).get('MD_CURRENCY'))


def _confirmed_no_data(fact):
    if fact.get('valueState') != 'NO_DATA' or fact.get('value') is not None or fact.get('precision') == 'display_only':
        return False
    source = (fact.get('formulaStructure') or {}).get('scenarioSource') or {}
    scenario = fact.get('dimensions', {}).get('MD_SCENE')
    return bool(scenario and source.get('valueScenario') == scenario and source.get('valueReference')
                and source.get('valueSource') == 'EXACT_BATCH' and source.get('valueState') == 'NO_DATA')


def source_number(fact, target):
    """Resolve a captured operand, distinguishing source null from unavailable data."""
    source_null = (fact.get('valueState') == 'NO_VALUE' and fact.get('value') is None
                   and fact.get('precision') != 'display_only')
    budget = (target.get('formulaArithmetic') == BUDGET_FORMULA
              and fact.get('formulaArithmetic') == BUDGET_FORMULA)
    if source_null and not budget:
        raise AnalysisError('FORMULA_SOURCE_VALUE_MISSING',
                            '来源已读取为空，且该来源未声明空值运算规则。', {'factRef': fact['factId']})
    no_data = _confirmed_no_data(fact)
    if not (source_null or no_data) and (fact.get('valueState') != 'PRESENT' or fact.get('precision') == 'display_only'):
        raise AnalysisError('FORMULA_VALUE_UNAVAILABLE', '公式引用包含未读、冲突或仅有显示精度的单元格。')
    source_currency = fact.get('dimensions', {}).get('MD_CURRENCY')
    target_currency = target.get('dimensions', {}).get('MD_CURRENCY')
    if budget and source_currency and target_currency and source_currency != target_currency:
        raise AnalysisError('FORMULA_UNIT_CONFLICT', '表内公式项的来源币种不同。')
    units_differ = (fact.get('unit'), fact.get('scale')) != (target.get('unit'), target.get('scale'))
    if units_differ and not (budget and (default_yuan_operand(fact, target) or default_yuan_operand(target, fact))):
        raise AnalysisError('FORMULA_UNIT_CONFLICT', '表内公式项的单位或缩放标注不一致。')
    if no_data:
        raise AnalysisError('FORMULA_SOURCE_VALUE_MISSING', '预算服务已查询该情景，回执为无数据。',
                            {'factRef': fact['factId']})
    return Decimal(0) if source_null else decimal_value(fact['value'])


def local_input_value(node, fact):
    """Charts consume the exact operands recorded by the formula evaluator."""
    values = node.get('localCheck', {}).get('inputValues')
    return values.get(fact['factId']) if values is not None else (
        fact.get('value') if fact.get('valueState') == 'PRESENT' else None)

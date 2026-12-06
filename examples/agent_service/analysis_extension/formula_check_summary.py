"""Explicit check scope from host calculations, independent of narrative wording."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import re


def checked_without_amount(check):
    return check.get('executionStatus') == 'COMPLETED' and check.get('completionReason') == 'SOURCE_VALUE_MISSING'


def summarize(trace):
    groups = {'MATCH': [], 'MISMATCH': [], 'BLOCKED': []}
    missing_amounts = []
    empty_result = checked_without_amount(trace)
    for node in trace.get('nodes', []):
        check = node.get('localCheck') or {}
        if check.get('status') == 'BLOCKED' and (checked_without_amount(check) or empty_result):
            missing_amounts.append(node['factRef'])
        elif check.get('status') in groups:
            groups[check['status']].append(node['factRef'])
    incomplete = bool(groups['BLOCKED']) or (trace.get('status', trace.get('recursiveStatus')) == 'BLOCKED' and not empty_result)
    status = 'NOT_CHECKED'
    if groups['MISMATCH']:
        status = 'MISMATCH'
    elif incomplete:
        status = 'INCOMPLETE'
    elif groups['MATCH'] and not missing_amounts:
        status = 'MATCH'
    return {'targetLocalCheck': deepcopy(trace.get('targetLocalCheck')),
            'arithmeticPolicy': trace.get('arithmeticPolicy'),
            'nullAsZeroRefs': deepcopy(trace.get('nullAsZeroRefs', [])),
            'localResults': local_results(trace),
            'capturedChainStatus': status, 'hasIncompleteLayers': incomplete,
            'matchedFactRefs': groups['MATCH'], 'mismatchedFactRefs': groups['MISMATCH'],
            'blockedFactRefs': groups['BLOCKED'],
            **({'missingAmountFactRefs': missing_amounts} if missing_amounts else {}),
            'externalFormulasVerified': False if trace.get('externalBoundaries') else None,
            'meaning': ('分别说明本层与整条依赖链的核对结果。预算服务确认无数据时保留空值，金额不足的层只说明构成。'
                        '表内规则允许空单元格按 0 运算时保留来源原值，除以 0 的处理也遵循表内规则。'
                        '尚未读取或读取失败的引用仍待处理。'),
            'presentationGuide': '解释公式构成时展示后台已返回的相关计算层及全部直接操作数：多项加减用现有横向瀑布图，其他关系用适用的公式图或步骤，下层可折叠；重点金额对比图不能代替完整构成。节点与明细标题使用真实科目或维度名称，结果节点使用目标名称。',
            **({'sourceValuePolicy': '预算服务来源值作为业务判断依据，复算差异另列为审核发现。不得因复算差异把来源结果改判、写成未确定，或要求核实差额后才能判断来源结果。'} if trace.get('arithmeticPolicy') else {})}


def local_results(trace):
    """Render only facts already computed by the formula engine, never causal/missing-item claims."""
    result = []
    for node in trace.get('nodes', []):
        check = node.get('localCheck') or {}
        status = check.get('status')
        if status not in ('MATCH', 'MISMATCH', 'BLOCKED'):
            continue
        item = {'factRef': node['factRef'], 'status': status, 'sourceValue': node.get('observed'),
                'calculatedValue': check.get('value'), 'difference': check.get('difference'),
                'differenceConvention': 'source_minus_immediate_inputs_calculation'}
        if status == 'BLOCKED':
            diagnostic = check.get('diagnostic') or next(iter(node.get('diagnostics', [])), {})
            item['diagnostic'] = deepcopy(diagnostic)
            if checked_without_amount(check) or checked_without_amount(trace):
                item['statement'] = '来源已查完，现有金额不足以核对本层差额。'
            else:
                item['statement'] = '本层复算受阻：' + (diagnostic.get('message') or '必要依赖或运算条件尚未满足。')
        elif status == 'MISMATCH':
            source_label = '空（运算按0）' if node.get('observed') is None and node.get('effectiveSourceValue') == '0' else item['sourceValue']
            item['statement'] = (f"来源值 {source_label}，本层复算值 {item['calculatedValue']}，"
                                 f"差额 {item['difference']}；两者不一致。")
        else:
            item['statement'] = '本层复算与来源值相符；这不代表整条依赖链已核对通过。'
        if node.get('arithmeticPolicy'):
            item.update(arithmeticPolicy=node['arithmeticPolicy'],
                        effectiveSourceValue=node.get('effectiveSourceValue'),
                        nullAsZeroRefs=deepcopy(check.get('nullAsZeroRefs', [])),
                        zeroDivisorCount=check.get('zeroDivisorCount', 0))
            if item['nullAsZeroRefs'] or (node.get('observed') is None and node.get('effectiveSourceValue') is not None):
                item['statement'] += ' 来源空值在运算及差额核对中按0处理，原始值仍为空。'
            if item['zeroDivisorCount']:
                item['statement'] += ' 除数为0的除法按预算规则返回0。'
        result.append(item)
    return result


def _contradicts_quoted_range(item, material):
    """Check the reviewer's exact, same-unit interval claim against the quoted report statement."""
    check = item.get('rangeCheck')
    statement = item.get('statement') or ''
    if not check or not statement or not item.get('evidenceRefs'):
        return False
    if not any(''.join(statement.split()) in ''.join((material.get(field) or '').split())
               for field in ('documentText', 'candidateAnswer')):
        return False
    try:
        value, lower, upper = (Decimal(check[key]) for key in ('value', 'lower', 'upper'))
    except (KeyError, TypeError, InvalidOperation):
        return False
    if not all(number.is_finite() for number in (value, lower, upper)) or lower > upper:
        return False
    # Only enforce numbers visible at the stated precision. A conversion, range
    # inferred from other paragraphs, or approximate description needs human/AI interpretation.
    tokens = re.findall(r'(?<![\d.])[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\d.])', statement)
    quoted = {Decimal(token.replace(',', '').replace('−', '-')) for token in tokens}
    if not {lower, value, upper} <= quoted:
        return False
    inside = lower <= value <= upper
    return (check.get('claim') == 'INSIDE_CLOSED' and not inside
            or check.get('claim') == 'OUTSIDE_CLOSED' and inside)


def _contradicts_table_order(item, material):
    """The reviewer identifies comparable rows. Verify the cited amounts in their original column."""
    check = item.get('orderingCheck') or {}
    refs = check.get('evidenceRefs') or []
    if len(refs) != 1 or refs[0] not in item.get('evidenceRefs', []):
        return False
    statement = ''.join((item.get('statement') or '').split())
    if not statement or not any(statement in ''.join((material.get(k) or '').split())
                                for k in ('documentText', 'candidateAnswer')):
        return False
    table = next((v for v in material.get('derived', []) if v.get('derivedId') == refs[0]), {})
    columns = [(i, col) for i, col in enumerate(table.get('columns', []))
               if isinstance(col, dict) and col.get('type') == 'DECIMAL_STRING'
               and check.get('column') in (col.get('name'), col.get('label'))]
    positions = [check.get(k) for k in ('leftRow', 'rightRow')]
    rows = table.get('rows') or []
    if len(columns) != 1 or any(type(i) is not int or i < 1 or i > len(rows) for i in positions):
        return False
    index, col = columns[0]
    def read(position):
        row = rows[position - 1]
        if isinstance(row, dict):
            return (row.get('values') or {}).get(col['name'])
        return row[index] if isinstance(row, list) and index < len(row) else None
    try:
        left, right = (Decimal(str(read(position))) for position in positions)
    except InvalidOperation:
        return False
    if not left.is_finite() or not right.is_finite():
        return False
    return (check.get('relation') == 'AT_MOST' and left > right
            or check.get('relation') == 'AT_LEAST' and left < right)


def normalize_review_issue(item, material):
    """A directly verified factual contradiction must survive review aggregation."""
    if item.get('code') == 'ANSWER_MISMATCH' and (
            _contradicts_quoted_range(item, material) or _contradicts_table_order(item, material)):
        return {**item, 'severity': 'BLOCKING'}
    if item.get('code') != 'CHECK_STATUS_MISMATCH' or not item.get('statement'):
        return item
    refs = set(item.get('evidenceRefs', []))
    for derived in material.get('derived', []):
        trace = derived.get('formulaTrace') or {}
        summary = summarize(trace)
        invalid = set(summary['blockedFactRefs'] + summary['mismatchedFactRefs'] + summary.get('missingAmountFactRefs', []))
        if invalid and (refs & invalid or derived.get('derivedId') in refs):
            return {**item, 'severity': 'BLOCKING'}
    return item

"""A direct-query writer can calculate against only the tables delivered in that reply."""
import ast
import re
from bisect import bisect_left
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP, localcontext
from unicodedata import normalize

from .models import AnalysisError


ARGUMENT = {'type': 'object', 'properties': {
    'table': {'type': 'string'}, 'column': {'type': 'string'},
    'operation': {'enum': ['MIN', 'MAX', 'COUNT', 'SUM']},
    'filters': {'type': 'object', 'additionalProperties': {'type': 'string'}}},
    'required': ['table', 'column', 'operation'], 'additionalProperties': False}
CALCULATION = {'type': 'object', 'properties': {
    'expression': {'type': 'string', 'description': '按顺序用 v0、v1 等引用下面的范围值，例如 v0 - v1。'},
    'decimalPlaces': {'type': 'integer', 'minimum': 0, 'maximum': 16, 'description': '可选。比例可指定需要展示的小数位。'},
    'inputs': {'type': 'array', 'items': ARGUMENT, 'minItems': 1, 'maxItems': 8}},
    'required': ['expression', 'inputs'], 'additionalProperties': False}


def slice_filter_guide(table):
    """Describe the subtotal/detail combinations actually present in this result."""
    from .business_tables import BUDGET_TOTAL_MEMBER
    domains = {key: {row['dimensions'].get(key) for row in table.rows} for key in table.display_dimensions}
    mixed = [key for key, values in domains.items() if BUDGET_TOTAL_MEMBER in values and len(values) > 1]
    if not mixed:
        return []
    grains = dict.fromkeys(tuple(row['dimensions'].get(key) == BUDGET_TOTAL_MEMBER for key in mixed)
                          for row in table.rows)
    lines = []
    for key in mixed:
        members = {row['dimensions'][key]: row['labels'][key] for row in table.rows if row['dimensions'].get(key)}
        shown = [f'{code} {label}' for code, label in members.items() if code != BUDGET_TOTAL_MEMBER]
        examples = '、'.join(shown[:8]) + ('等' if len(shown) > 8 else '')
        lines.append(f'{key} 的合计成员是 {BUDGET_TOTAL_MEMBER}，明细成员有 {examples}。')
    levels = [' / '.join(key + ('合计' if total else '明细') for key, total in zip(mixed, grain))
              for grain in grains]
    lines.append('表内已有的组合：' + '；'.join(levels))
    return lines


def request_schema(tables, *, independent_amounts=False):
    from copy import deepcopy
    schema = deepcopy(CALCULATION)
    fields = schema['properties']['inputs']['items']['properties']
    fields['table']['enum'] = list(tables)
    fields['column']['enum'] = sorted({key for _, _, _, columns, _ in tables.values() for key, _ in columns})
    dimensions = {key for _, _, _, _, dims in tables.values() for key, _ in dims}
    member = {'oneOf': [{'type': 'string'}, {'type': 'array', 'items': {'type': 'string'},
                                             'minItems': 1, 'maxItems': 100, 'uniqueItems': True}]}
    fields['filters'] = {'type': 'object', 'properties': {key: member for key in sorted(dimensions)},
                         'additionalProperties': False, 'description': '按维度选择一个成员或一组成员。使用原表编码或名称。'}
    if independent_amounts:
        del schema['properties']['expression']
        schema['properties']['presentation'] = {
            'enum': ['VALUES', 'TOTAL', 'DIFFERENCE'],
            'description': 'VALUES 分别列出各指标或期间的值，TOTAL 合计一个指标范围，DIFFERENCE 比较同一指标的两个范围。'}
        schema['required'] = ['presentation', 'inputs']
    return schema


async def compute_slice_amounts(turn, request, tables):
    """Keep independent measures separate unless the source establishes a common measure."""
    if not isinstance(request, dict):
        raise AnalysisError('INVALID_CALCULATION', '请提供展示方式和所选范围。')
    mode, inputs = request.get('presentation'), request.get('inputs')
    if (not isinstance(inputs, list) or not 1 <= len(inputs) <= 8
            or any(not isinstance(item, dict) for item in inputs) or 'expression' in request):
        raise AnalysisError('INVALID_CALCULATION', '分别列值、单项合计或两项差额须使用来源范围。')
    if mode == 'VALUES':
        operands = [('v0', [item]) for item in inputs]
    elif mode == 'TOTAL' and len(inputs) == 1 and inputs[0].get('operation') == 'SUM':
        operands = [('v0', inputs)]
    elif (mode == 'DIFFERENCE' and len(inputs) == 2 and
          all(inputs[0].get(key) == inputs[1].get(key) for key in ('table', 'column', 'operation'))):
        operands = [('v0 - v1', inputs)]
    else:
        raise AnalysisError('INCOMPARABLE_AMOUNT',
                            '不同指标请分别列值。合计取同一指标的一个范围，差额取同一指标、同一取值方式的两个范围。')
    publication = []
    for expression, selected in operands:
        calc = {'expression': expression, 'inputs': selected}
        if 'decimalPlaces' in request:
            calc['decimalPlaces'] = request['decimalPlaces']
        await compute(turn, calc, tables, publication=publication)
    return publication


POINT_OPERATIONS = {'DIFFERENCE':'v0 - v1', 'PERCENT_OF':'v0 / v1 * 100',
                    'PERCENT_CHANGE':'(v0 - v1) / v1 * 100'}


def point_comparison_schema(tables):
    member = {'enum':list(tables)}
    choice = {'type':'object','properties':{'operation':{'enum':list(POINT_OPERATIONS)},'left':member,'right':member},
              'required':['operation','left','right'],'additionalProperties':False}
    return {'type':'object','properties':{'calculations':{'type':'array','items':choice,'uniqueItems':True}},
            'required':['calculations'],'additionalProperties':False}


def compute_period_comparisons(choices, operands):
    """Only amounts checked against the application's period coverage enter these calculations."""
    from numeric_tools import calculate
    from .formatting import grouped_value
    lines = []
    for choice in choices:
        left, right = choice.get('left'), choice.get('right')
        op = choice.get('operation')
        if op not in POINT_OPERATIONS or left not in operands or right not in operands or left == right:
            raise AnalysisError('INVALID_VALUE_REFERENCE', '请选择两个不同的已核实期间金额。')
        a, b = operands[left], operands[right]
        if any(a[k] != b[k] for k in ('unit','currency','scale')):
            raise AnalysisError('INCOMPATIBLE_UNIT', '请选择币种、计量单位和缩放一致的期间金额。')
        if op != 'DIFFERENCE' and not Decimal(str(b['value'])):
            lines.append(f"{a['label']}与{b['label']}的比率无法计算，分母为零。")
            continue
        value = calculate(POINT_OPERATIONS[op], {'v0':a['value'], 'v1':b['value']},
                          decimalPlaces=None if op == 'DIFFERENCE' else 2)['value']
        unit = ('个百分点' if a['unit'] in ('%', '％') else a['unit']) if op == 'DIFFERENCE' else '%'
        wording = {'DIFFERENCE': '减去{}的差额', 'PERCENT_OF': '占{}的比例', 'PERCENT_CHANGE': '相对{}的增减率'}[op]
        lines.append(f"{a['label']}{wording.format(b['label'])}为 {grouped_value(value)}{unit}。")
    return list(dict.fromkeys(lines))


async def compute_point_comparisons(turn, choices, tables):
    """Every operand is a single identified, present cell; accumulate only validated outputs."""
    from .formatting import grouped_value
    lines = []
    for item in choices:
        operation = item.get('operation')
        left, right = item.get('left'), item.get('right')
        if operation not in POINT_OPERATIONS or left not in tables or right not in tables or left == right:
            raise AnalysisError('INVALID_VALUE_REFERENCE','请为本项运算选择两个不同的来源单元格。')
        inputs = [{'table':ref,'column':tables[ref][3][0][0],'operation':'SUM'} for ref in (left,right)]
        request = {'expression':POINT_OPERATIONS[operation],'inputs':inputs}
        if operation != 'DIFFERENCE':
            request['decimalPlaces'] = 2
        result = []
        await compute(turn,request,tables,result_figures=result)
        if not result or operation.startswith('PERCENT_') and result[0][1] != '%':
            raise AnalysisError('INCOMPATIBLE_UNIT','比较结果未取得与所选运算相符的计量单位。')
        value, unit = result[0]
        source, other = tables[left][2], tables[right][2]
        wording = {'DIFFERENCE':f'{source}减去{other}的差额', 'PERCENT_OF':f'{source}占{other}的比例',
                   'PERCENT_CHANGE':f'{source}相对{other}的增减率'}[operation]
        lines.append(f'{wording}为 {grouped_value(value)}{unit}。')
    return list(dict.fromkeys(lines))


_PREFIX = {'百': 100, '千': 1000, '万': 10000, '亿': 100000000}
_NUMBER = r'(?<![A-Za-z_0-9.])(?P<n>[+\-−]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)'
_CURRENCY = ('人民币元', '美元', '港元', '欧元', '日元', '英镑', '元')


def _quantity_unit(unit):
    unit = normalize('NFKC', unit or '').strip()
    prefix = unit[:1]
    factor = _PREFIX.get(prefix, 1)
    base = unit[1:] if factor != 1 else unit
    return ('元' if base == '人民币元' else base), factor


def comparison_thresholds(condition, target_units):
    if not isinstance(condition, dict):
        return []
    values = [v for child in condition.get('children', []) for v in comparison_thresholds(child, target_units)]
    if condition.get('operator') in {'LT', 'LE', 'GT', 'GE', 'EQ', 'NE', 'LTE', 'GTE'}:
        value = str(condition.get('value', ''))
        if re.fullmatch(r'[+\-]?\d+(?:\.\d+)?', value):
            units = target_units.get(condition.get('targetId'), set())
            if len(units) == 1:
                unit, factor = _quantity_unit(next(iter(units)))
                values.append((Decimal(value) * factor, unit))
            values.append((Decimal(value), None))
    return values


def unsupported_figures(text, figures, *, labels=(), thresholds=()):
    """Check explicit quantities in prose against the displayed facts and successful calculations."""
    units = set(_CURRENCY) | {'%', '个百分点'}
    values = defaultdict(set)
    text = normalize('NFKC', text).replace('−', '-')
    numeric_names = sorted({normalize('NFKC', name) for name in labels if isinstance(name, str)
                            and re.search(r'\d', name) and re.search(r'[^\d.,\s+\-]', name)}, key=len, reverse=True)
    if numeric_names:
        text = re.sub('(?:' + '|'.join(map(re.escape, numeric_names)) + r')(?![0-9])', '〔名称〕', text)
    # A shared month suffix applies to every member of an enumeration.
    month = r'(?:0?[1-9]|1[0-2])'
    text = re.sub(r'(?<![\d.])' + month + r'(?:\s*[、和与及]\s*' + month + r')+\s*月', '〔月份〕', text)
    raw_values = set()
    for value, unit in figures:
        base, factor = _quantity_unit(unit)
        if base:
            units.add(base)
        number = Decimal(str(value))
        raw_values.add(number)
        with localcontext() as context:
            context.prec = 512
            values[base].add(number * factor)
    sorted_values = {unit: sorted(numbers) for unit, numbers in values.items()}
    raw_values = sorted(raw_values)
    suffix = '|'.join(re.escape(unit) for unit in sorted(units, key=len, reverse=True))
    pattern = re.compile(_NUMBER + rf'(?:\s*(?P<unit>[百千万亿]?(?:{suffix})|[千万亿]))?(?![A-Za-z_0-9])')
    missing = []
    for match in pattern.finditer(text):
        raw, unit = match.group('n', 'unit')
        if not unit:
            # Years, ranges and structural counts describe the table, not a monetary or measured result.
            if re.match(r'\s*(?:(?:[-—–~～至到]\s*\d+)\s*)?(?:年|月|季度|日|个|家|项|类|笔|行|列|条|种|次|名|组|期|位|张|季)', text[match.end():]):
                continue
            if re.search(r'(?:第|TOP|前)\s*$', text[:match.start()], re.I):
                continue
        number = Decimal(raw.replace(',', '').replace('−', '-'))
        base, factor = _quantity_unit(unit)
        prefix = text[:match.start()]
        if ((number * factor, base if unit else None) in thresholds
                and re.search(r'(?:[<>≥≤＝=]|大于|小于|不少于|不超过|超过|高于|低于|等于)\s*$', prefix)):
            continue
        if not number and re.search(r'(?:非|不能(?:视|算|当)(?:作|成|为)|不能按|并非|不等于)\s*$', prefix):
            continue
        candidates = sorted_values.get(base, ()) if unit else raw_values
        with localcontext() as context:
            context.prec = 512
            target = number * factor
            i = bisect_left(candidates, target)
            approximate = (factor != 1 or base == '%' and number.as_tuple().exponent < 0
                           or re.search(r'(?:约|大约|接近|约为)\s*$', prefix))
            if any(value == target or approximate and (value / factor).quantize(
                    Decimal(1).scaleb(number.as_tuple().exponent), rounding=ROUND_HALF_UP) == number
                   for value in candidates[max(0, i-1):i+1]):
                continue
        missing.append(match.group().strip())
    return list(dict.fromkeys(missing))


async def compute(turn, request, tables, *, figures=None, publication=None, result_figures=None, source_measure_sums=False):
    from .value_references import calculate_references, reference_context
    from numeric_tools import calculate
    if not isinstance(request, dict) or not isinstance(request.get('expression'), str):
        raise AnalysisError('INVALID_VALUE_REFERENCE', '简述计算需要表达式和所选范围。')
    inputs = request.get('inputs')
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= 8:
        raise AnalysisError('INVALID_VALUE_REFERENCE', '简述计算可选择 1 至 8 个已交付的范围。')
    refs, labels = {}, []
    for i, item in enumerate(inputs):
        if not isinstance(item, dict) or not isinstance(item.get('table'), str) or item['table'] not in tables:
            raise AnalysisError('TABLE_NOT_FOUND', '简述计算引用的表不在本次查询内。')
        capture_ref, table_ref, name, columns, _ = tables[item['table']]
        filters = item.get('filters', {})
        if not isinstance(filters, dict) or any(not (isinstance(v, str) or isinstance(v, list) and
                1 <= len(v) <= 100 and all(isinstance(m, str) for m in v)) for v in filters.values()):
            raise AnalysisError('INVALID_TABLE_FILTER', '每个筛选维度需要一个成员或一组成员。')
        cols = dict(columns)
        column = item.get('column')
        if not isinstance(column, str) or column not in cols:
            raise AnalysisError('INVALID_TABLE_COLUMNS', '简述计算引用的列不在该表内。')
        refs['v' + str(i)] = {'captureRef': capture_ref, 'tableRef': table_ref, 'columnRef': column,
                              'aggregation': item.get('operation'), 'filters': [
                                  {'column': k, 'operator': 'IN' if isinstance(v, list) else 'EQ', 'value': v} for k, v in filters.items()]}
        labels.append(f"v{i} {name} {cols[column]} {filters} {item.get('operation')}")
    if source_measure_sums:
        from .arithmetic_contract import parse_arithmetic
        for node in ast.walk(parse_arithmetic(request['expression'])):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                addends = [refs[n.id] for n in ast.walk(node) if isinstance(n, ast.Name) and n.id in refs]
                if len({(v['tableRef'], v['columnRef']) for v in addends}) > 1:
                    raise AnalysisError('INCOMPARABLE_AMOUNT', '比例中的加总须有同一指标的来源范围。不同指标可分别展示。')
    calculation = {'expression': request['expression'], 'valueRefs': refs}
    if 'decimalPlaces' in request:
        calculation['decimalPlaces'] = request['decimalPlaces']
    def evaluate(**kwargs):
        try:
            return calculate(**kwargs)
        except AnalysisError as e:
            if e.code != 'PRECISION_REQUIRED' or 'decimalPlaces' in kwargs:
                raise
            return calculate(**kwargs, decimalPlaces=16)
    with reference_context(turn.service, None):
        result = await calculate_references(calculation, evaluate)
    details = result['sourceReferences'][0]['inputs']
    typed_result = (_result_figures(request['expression'], details, result['value'])
                    if figures is not None or publication is not None or result_figures is not None else [])
    if result_figures is not None:
        result_figures.extend(typed_result)
    if figures is not None:
        figures.extend((item['value'], item.get('unit') or '') for item in details)
        figures.extend(typed_result)
        figures.append((result['value'], ''))
    if publication is not None:
        amount, unit = typed_result[0] if typed_result else (result['value'], '')
        publication.append((_calculation_text(request, tables, details, amount, unit), unit))
    return '\n'.join(f"{label} = {item['value']} {item.get('unit') or ''} {item.get('extrema', '')}"
                     for label, item in zip(labels, details)) + '\n' + request['expression'] + ' = ' + result['value']


def _calculation_text(request, tables, inputs, amount, unit):
    """Render the exact calculation selected by the writer with its source and filters."""
    from .formatting import grouped_value
    operations = {'SUM': '合计', 'MIN': '最低值', 'MAX': '最高值', 'COUNT': '有值项数'}
    lines = []
    for item, checked in zip(request['inputs'], inputs):
        _, _, table, columns, dims = tables[item['table']]
        dim_labels = dict(dims)
        scope = [f"{dim_labels.get(key, key)}为{'、'.join(member) if isinstance(member, list) else member}"
                 for key, member in item.get('filters', {}).items()]
        qualified = '、'.join([table, dict(columns)[item['column']], *scope])
        source_unit = checked.get('unit') or ''
        lines.append(f'{qualified}，{operations[item["operation"]]}为 {grouped_value(checked["value"])}{source_unit}。')
    expression = request['expression'].strip()
    if len(inputs) == 1 and expression == inputs[0]['variable']:
        return '\n'.join(lines)
    by_variable = {item['variable']: grouped_value(item['value']) for item in inputs}
    operation = re.sub(r'\bv\d+\b', lambda match: by_variable[match[0]], expression)
    lines.append(f'按 {operation} 计算，结果为 {grouped_value(amount)}{unit}。')
    return '\n'.join(lines)


def _result_figures(expression, inputs, value):
    """Attach units only to like-unit arithmetic or to a ratio of like-unit amounts."""
    from .arithmetic_contract import parse_arithmetic
    units = {item['variable']: item.get('unit') or '' for item in inputs}
    def additive_unit(node):
        names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and n.id in units}
        if not names or any(isinstance(n, (ast.Mult, ast.Div, ast.Constant)) for n in ast.walk(node)):
            return None
        selected = {units[n] for n in names}
        return selected.pop() if len(selected) == 1 else None
    def without_hundred(node):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            for scalar, other in ((node.right, node.left), (node.left, node.right)):
                if isinstance(scalar, ast.Constant) and scalar.value == 100:
                    return other
        return node
    root = parse_arithmetic(expression).body
    unit = additive_unit(root)
    if unit is not None:
        if unit in ('%', '％') and isinstance(root, ast.BinOp) and isinstance(root.op, ast.Sub):
            return [(value, '个百分点'), (value, '%')]
        return [(value, unit)]
    ratio = without_hundred(root)
    if not isinstance(ratio, ast.BinOp) or not isinstance(ratio.op, ast.Div):
        return []
    numerator = without_hundred(ratio.left) if root is ratio else ratio.left
    unit = additive_unit(numerator)
    if unit is None or unit != additive_unit(ratio.right):
        return []
    with localcontext() as context:
        context.prec = 512
        percent = Decimal(value) if root is not ratio or numerator is not ratio.left else Decimal(value) * 100
    return [(percent, '%')]

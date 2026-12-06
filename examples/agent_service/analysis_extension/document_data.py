"""Layout-neutral, exact datasets for model-authored documents."""
from copy import deepcopy
from decimal import Decimal, DecimalException, Inexact, localcontext
import re

from .comparison_scenes import affine
from .budget_variance import comparison_coordinate, variance_dataset, variance_selection
from .formulas import Expression
from .formula_arithmetic import default_yuan_operand, local_input_value
from .formatting import number_text, validate_number_format
from .models import AnalysisError, decimal_value, decimal_text, digest


def budget_actual_pair(value, facts, contexts):
    if value.get('operator') == 'ARITHMETIC':
        return budget_actual_operands(value.get('inputRefs') or [], facts, contexts)
    return None


def budget_actual_operands(refs, facts, contexts):
    """The comparison chart plots the two source amounts in budget/actual order."""
    if len(refs) != 2 or any(not isinstance(ref, str) or ref not in facts for ref in refs):
        return None
    by_scene = {facts[ref].get('dimensions', {}).get('MD_SCENE'): facts[ref] for ref in refs}
    if set(by_scene) != {'BUDGET', 'ACTUAL'}:
        return None
    budget, actual = by_scene['BUDGET'], by_scene['ACTUAL']
    source = comparison_coordinate(budget, contexts)
    same_units = (budget.get('unit'), budget.get('scale')) == (actual.get('unit'), actual.get('scale'))
    if not (same_units or default_yuan_operand(budget, actual) or default_yuan_operand(actual, budget)):
        return None
    if source is None or source != comparison_coordinate(actual, contexts) or any(f.get('valueState') != 'PRESENT'
            or f.get('valueType', 'DECIMAL_STRING') != 'DECIMAL_STRING' for f in (budget, actual)):
        return None
    return budget, actual


def selected_budget_actual(artifact, facts, contexts):
    """Identify one comparable subject from an explicit selection or the two formula targets."""
    groups = [g for g in artifact.get('scope', {}).get('inputGroups', []) if g.get('role') in ('PRIMARY', 'REFERENCE')]
    if groups:
        if (len(groups) != 2 or not any(g['role'] == 'PRIMARY' for g in groups)
                or any(not g.get('complete') or len(g.get('factRefs', [])) != 1 for g in groups)):
            return None, None
        refs = [g['factRefs'][0] for g in groups]
    else:
        refs = list(dict.fromkeys((v.get('formulaTrace') or {}).get('targetFactRef')
                    for v in artifact.get('derivedValues', []) if v.get('operator') == 'FORMULA_CHECK'))
    pair = budget_actual_operands(refs, facts, contexts)
    return ('source_pair_' + digest([f['factId'] for f in pair])[:24], pair) if pair else (None, None)


def ordered_table(ref, records):
    from .business_dataset import table
    columns = [{'name': name, 'label': label, 'type': kind} for name, label, kind in (
        ('factRef', '来源引用', 'STRING'), ('objectLabel', '对象', 'STRING'), ('value', '数值', 'DECIMAL_STRING'),
        ('display', '展示值', 'STRING'), ('unit', '计量单位', 'STRING'))]
    return table(columns, records, ref=ref, kind='ORDERED')


def budget_actual_dataset(ref, pair, fmt):
    unit = pair[0].get('unit') or pair[1].get('unit') or ''
    records = [{**fact_record(fact, fmt), 'objectLabel': label, 'unit': unit}
               for fact, label in zip(pair, ('预算数', '实际数'))]
    return ordered_table(ref, records)


def compile_datasets(artifact, specifications):
    if not isinstance(specifications, list) or len(specifications) > 50:
        raise AnalysisError('INVALID_DOCUMENT_DATASET', 'datasets 最多 50 个集合。', {'path': '/document/datasets'})
    facts = {f['factId']: f for f in artifact['facts']}
    contexts = {item['sourceContextId']: item for item in artifact.get('sourceContexts', [])}
    from .presentation_options import label_resolver
    labels = artifact.get('presentation', {}).get('labels') or []
    measure_names = label_resolver(artifact)(labels, '/presentation/labels')['measure'] if labels else {}
    derived = {v['derivedId']: v for v in artifact['derivedValues']}
    selected_ref, selected_pair = selected_budget_actual(artifact, facts, contexts)
    result, refs = {}, set()
    for index, spec in enumerate(specifications):
        path = f'/document/datasets/{index}'
        try:
            if not isinstance(spec, dict) or set(spec) - {'key', 'valueRef', 'nodeRefs', 'format'}:
                raise AnalysisError('INVALID_DOCUMENT_DATASET', '集合仅接受 key/valueRef/nodeRefs/format。')
            key = spec.get('key')
            if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}', key) or key in result:
                raise AnalysisError('INVALID_DOCUMENT_DATASET', '集合 key 必须唯一，使用字母开头的 1～64 位标识。')
            ref = spec.get('valueRef')
            fmt = spec.get('format')
            if fmt is not None: validate_number_format(fmt)
            if isinstance(ref, str) and ref.startswith('budget_variance_') and 'nodeRefs' not in spec:
                selection = variance_selection(artifact, facts, contexts)
                if selection and ref == selection[0]:
                    result[key], used = variance_dataset(selection, fmt)
                    refs.update(used)
                    continue
            if selected_pair and ref == selected_ref and 'nodeRefs' not in spec:
                source_refs = [f['factId'] for f in selected_pair]
                result[key] = {**budget_actual_dataset(ref, selected_pair, fmt), 'valueRef': ref, 'inputRefs': source_refs}
                refs.update(source_refs)
                continue
            value = derived.get(ref) if isinstance(ref, str) else None
            if value is None:
                raise AnalysisError('INVALID_VALUE_REF', '集合 valueRef 引用当前版本的 SORT/RANK、FORMULA_CHECK 或 RECONCILE 结果。')
            # 缺值公式仍有可解释的真实结构和来源值；集合保留断点与 null，
            # 不因此把不可执行字段当成成功数值，标量绑定仍按字段检查。
            formula_diagnostic = (value.get('operator') == 'FORMULA_CHECK'
                                  and value.get('calculationValidation') == 'BLOCKED'
                                  and bool(value.get('formulaTrace', {}).get('nodes')))
            if value.get('calculationValidation') != 'PASS' and not formula_diagnostic:
                raise AnalysisError('UNSUPPORTED_CLAIM', '该计算未通过执行条件检查，不能绑定集合。')
            if 'nodeRefs' in spec and value['operator'] != 'FORMULA_CHECK':
                raise AnalysisError('INVALID_DOCUMENT_DATASET', 'nodeRefs 仅用于 FORMULA_CHECK。')
            pair = budget_actual_pair(value, facts, contexts)
            if pair:
                data = budget_actual_dataset(ref, pair, fmt)
            elif value['operator'] in ('SORT', 'RANK'):
                from .business_dataset import rows as named_rows
                data = ordered_table(ref, [fact_record(facts[key], fmt) for key in value['orderedFactIds']])
                data.update(direction=value.get('direction', 'desc'),
                            unavailable=named_rows(data['columns'], [fact_record(facts[key], fmt) for key in
                                       value.get('unavailableFactIds', [])], prefix=ref + ':unavailable'))
            elif value['operator'] == 'FORMULA_CHECK':
                data = formula_dataset(value, facts, spec.get('nodeRefs'), fmt, measure_names)
            elif value['operator'] in ('PYTHON', 'DESCRIBE') and value.get('outputKind') in ('TABLE', 'CHART_DATA'):
                from .business_dataset import table
                data = table(value['columns'], value['rows'], ref=ref)
                data['inputRefs'] = value['inputRefs']
                if value.get('pythonRunRef'):
                    data['pythonRunRef'] = value['pythonRunRef']
                if value['operator'] == 'DESCRIBE':
                    data.update(statistics=deepcopy(value['statistics']), counts=deepcopy(value['counts']),
                                meaning=value['meaning'], denominator=deepcopy(value['denominator']))
                    if value.get('direction') in ('asc', 'desc'):
                        data['direction'] = value['direction']
            elif value['operator'] == 'RECONCILE':
                data = {'kind': 'RECONCILIATION', 'parent': fact_record(facts[value['inputRefs'][0]], fmt),
                        'children': [fact_record(facts[ref], fmt) for ref in value['inputRefs'][1:]],
                        'relationRef': value.get('relationRef') or value.get('reconciliation', {}).get('relationRef'),
                        'status': value['reconciliation']['status'], 'expectation': value['reconciliation']['expectation'],
                        'values': {key: amount(value['reconciliation'].get(source), fmt)
                                   for key, source in (('sourceValue', 'parentValue'), ('childSum', 'childSum'), ('difference', 'difference'))}}
            else:
                raise AnalysisError('INVALID_DOCUMENT_DATASET', '集合只接受排序、公式追溯或汇总核对结果；标量使用 bindings。')
            if value['operator'] in ('SORT', 'RANK', 'DESCRIBE'):
                from .display_tables import comparison_labels
                comparison_labels(data, facts)
            if data.get('direction') in ('asc', 'desc'):
                data['directionLabel'] = '从小到大' if data['direction'] == 'asc' else '从大到小'
            data['valueRef'] = value['derivedId']
            result[key] = data
            refs.add(value['derivedId'])
        except AnalysisError as exc:
            raise AnalysisError(exc.code, str(exc), {**(exc.details or {}), 'path': path}) from exc
    return result, refs


def amount(raw, fmt):
    # 显示舍入不参与精确计算，不能因外层开启 Inexact 陷阱而丢失公式贡献。
    with localcontext() as context:
        context.traps[Inexact] = False
        return {'value': raw, 'display': '' if raw is None else number_text(raw, fmt, grouping=True)}


def fact_context(fact):
    """Frozen identity and periods, without selecting a business label or layout."""
    return {key: deepcopy(fact.get(key)) for key in (
        'objectId', 'period', 'executionPeriod', 'bindingRef', 'measureCode', 'sourceContextId')}


def fact_record(fact, fmt):
    from .dimension_display import visible_headers
    return {**fact_context(fact), 'factRef': fact['factId'], 'objectLabel': fact.get('objectLabel', ''),
            'headers': visible_headers(fact), 'unit': fact.get('unit') or '',
            'valueState': fact['valueState'], **amount(fact['value'] if fact['valueState'] == 'PRESENT' else None, fmt)}


def formula_dataset(value, facts, node_refs, fmt, aliases=None):
    trace = value['formulaTrace']
    known = {node['factRef']: node for node in trace['nodes']}
    if node_refs is None:
        node_refs = [ref for ref, node in known.items() if node.get('expression') and not node.get('boundary')]
    if (not isinstance(node_refs, list) or not node_refs or len(node_refs) > 200
            or any(not isinstance(ref, str) or ref not in known for ref in node_refs)
            or len(set(node_refs)) != len(node_refs)):
        raise AnalysisError('INVALID_DOCUMENT_DATASET', 'nodeRefs 选择实际 formulaTrace.nodes[].factRef，不能重复；每层保留全部直接操作数。')
    nodes = []
    pending = {(entry['targetFactRef'], entry.get('address')): entry.get('reason')
               for entry in trace.get('pendingDependencies', []) if entry.get('targetFactRef')}
    for ref in node_refs:
        node = known[ref]
        if ref not in facts:
            raise AnalysisError('INVALID_DOCUMENT_DATASET', '构成节点尚无可定位的来源记录。')
        if not node.get('expression') or node.get('boundary'):
            raise AnalysisError('INVALID_DOCUMENT_DATASET', 'nodeRefs 须选择可展开的公式节点，叶子/外部边界不会生成计算层。')
        from .formula_labels import component_labels
        from .formatting import formula_text
        dependencies = node['dependencies']
        bound = [dep for dep in dependencies if dep.get('factRef') in facts]
        unresolved = [{'address': dep['address'], 'reason': pending.get((ref, dep['address'])) or 'DEPENDENCY_NOT_RESOLVED'}
                      for dep in dependencies if dep.get('factRef') not in facts]
        references = dict.fromkeys([ref] + [dep['factRef'] for dep in bound])
        labels = component_labels([facts[key] for key in references], aliases or {})
        operands = [{**fact_record(facts[dep['factRef']], fmt), 'shortLabel': labels[dep['factRef']]} for dep in bound]
        for operand in operands:
            if node.get('arithmeticPolicy'):
                operand['calculationValue'] = amount(local_input_value(node, facts[operand['factRef']]), fmt)
                operand['nullAsZero'] = operand['factRef'] in node.get('localCheck', {}).get('nullAsZeroRefs', [])
        address_refs = {dep['address']: dep['factRef'] for dep in bound}
        tree = Expression(node['expression']).tree
        local_checked = not unresolved and node.get('localCheck', {}).get('status') in ('MATCH', 'MISMATCH')
        recursive_checked = not unresolved and node.get('status') in ('MATCH', 'MISMATCH')
        item = {**fact_record(facts[ref], fmt), 'operands': operands, 'shortLabel': labels[ref],
                'sourceExpression': node['expression'],
                'displayExpression': formula_text(tree, {addr: labels[key] for addr, key in address_refs.items()}),
                'cellAddress': facts[ref].get('cellAddress'),
                'localStatus': node.get('localCheck', {}).get('status'), 'recursiveStatus': node.get('status'),
                'expressionTree': reference_tree(tree, address_refs),
                'values': {key: amount(raw, fmt) for key, raw in {
                    'sourceValue': facts[ref].get('value') if facts[ref].get('valueState') == 'PRESENT' else None,
                    'localValue': node.get('localCheck', {}).get('value') if local_checked else None,
                    'localDifference': node.get('localCheck', {}).get('difference') if local_checked else None,
                    'recursiveValue': node.get('recalculated') if recursive_checked else None,
                    'recursiveDifference': node.get('difference') if recursive_checked else None,
                    'propagatedDifference': node.get('propagatedDifference') if recursive_checked else None}.items()},
                'differenceOriginRefs': deepcopy(node.get('differenceOriginRefs', [])),
                'arithmeticPolicy': node.get('arithmeticPolicy'),
                'effectiveSourceValue': amount(node.get('effectiveSourceValue', node.get('observed')), fmt),
                'nullAsZeroRefs': deepcopy(node.get('localCheck', {}).get('nullAsZeroRefs', [])),
                'zeroDivisorCount': node.get('localCheck', {}).get('zeroDivisorCount', 0),
                'additive': False}
        if unresolved:
            item.update(unresolvedOperands=unresolved, localStatus='BLOCKED', recursiveStatus='BLOCKED')
            nodes.append(item)
            continue
        # Exact coefficients are an optional capability, never a business attribution.
        try:
            with localcontext() as context:
                context.prec = 512
                context.traps[Inexact] = True
                coefficients = {}
                for address, coefficient in affine(tree):
                    coefficients[address] = coefficients.get(address, Decimal(0)) + coefficient
                contributions = []
                for dep, operand in zip(node['dependencies'], operands):
                    coefficient = coefficients.get(dep['address'], Decimal(0))
                    effective = local_input_value(node, facts[operand['factRef']])
                    raw = None if effective is None else decimal_text(coefficient * decimal_value(effective))
                    contributions.append({'factRef': dep['factRef'], 'coefficient': decimal_text(coefficient), **amount(raw, fmt)})
                item.update(additive=True, contributions=contributions,
                            constant=amount(decimal_text(coefficients.get(None, Decimal(0))), fmt))
                trend = formula_period_trend(item, facts[ref], [facts[op['factRef']] for op in operands])
                if trend is not None:
                    item['periodTrend'] = trend
                else:
                    waterfall = formula_waterfall(item, fmt)
                    if waterfall is not None:
                        item['waterfall'] = waterfall
        except (AnalysisError, DecimalException):
            pass  # A nonlinear formula retains its tree and operands, without fake additive bars.
        nodes.append(item)
    from .native_analysis import formula_check_summary
    return {'kind': 'FORMULA', 'targetFactRef': trace['targetFactRef'], 'nodes': nodes,
            **({'scenarioFormula': deepcopy(trace['scenarioFormula'])} if trace.get('scenarioFormula') else {}),
            'checkSummary': formula_check_summary(trace),
            'differenceConvention': 'source minus calculated; local uses direct source inputs; recursive expands internal formulas'}


def formula_period_trend(node, parent, inputs):
    """Prove an additive partition of one cell's period using the bound formula and full coordinates."""
    from .budget_period_selection import bounds
    from .dimension_display import hidden_dimensions
    from .period_trends import Group, observed_period, plot_geometry
    outer = bounds(observed_period(parent))
    if (not outer or len(inputs) < 2 or 'DATATIME' in hidden_dimensions(parent)
            or node['constant']['value'] != '0' or any(Decimal(c['coefficient']) != 1 for c in node['contributions'])):
        return None

    def identity(fact):
        return (fact.get('bindingRef'), fact.get('sourceContextId'), fact.get('measureCode') or fact.get('sourceMeasureCode'),
                fact.get('unit'), fact.get('scale'), {k: v for k, v in (fact.get('dimensions') or {}).items() if k != 'DATATIME'})

    expected = identity(parent)
    if not all(expected[:3]) or any(identity(fact) != expected for fact in inputs):
        return None
    periods = [observed_period(fact) for fact in inputs]
    spans = [bounds(period) for period in periods]
    if (None in spans or any('DATATIME' in hidden_dimensions(fact) for fact in inputs)
            or len({period[4] for period in periods}) != 1 or len(set(periods)) != len(periods)):
        return None
    spans.sort()
    if spans[0][0] != outer[0] or spans[-1][1] != outer[1] or any(a[1] != b[0] for a, b in zip(spans, spans[1:])):
        return None
    group = Group(('formula', node['factRef']), node['shortLabel'], node.get('unit') or '', parent.get('formName') or '')
    for fact, period in zip(inputs, periods):
        value = fact.get('value') if fact.get('valueState') == 'PRESENT' else None
        group.add((), (), period, None, value, fact['factId'])
    chart = group.chart()
    return plot_geometry(chart) if chart else None


def formula_waterfall(node, fmt):
    """用本层实际运算输入生成累计区间；未取得或不可用的输入不生成完整图。"""
    local_value = node['values']['localValue']['value']
    contributions = node['contributions']
    if local_value is None or any(item['value'] is None for item in contributions):
        return None
    names = {item['factRef']: item.get('shortLabel') or ' / '.join(str(part) for part in item.get('headers') or [] if part) or '来源未提供名称'
             for item in [node, *node['operands']]}
    steps, current = [], Decimal(0)
    for contribution in contributions:
        end = current + decimal_value(contribution['value'])
        steps.append({**contribution, 'kind': 'CONTRIBUTION', 'label': names[contribution['factRef']],
                      'start': decimal_text(current), 'end': decimal_text(end)})
        current = end
    constant = decimal_value(node['constant']['value'])
    if constant:
        end = current + constant
        steps.append({'kind': 'CONSTANT', 'label': '公式常数', **node['constant'],
                      'start': decimal_text(current), 'end': decimal_text(end)})
        current = end
    # 终点只能是完整公式的本层计算值，不能用来源值或差额补齐。
    if current != decimal_value(local_value):
        return None
    steps.append({'kind': 'TOTAL', 'factRef': node['factRef'], 'label': names[node['factRef']], 'headers': deepcopy(node.get('headers', [])),
                  **amount(local_value, fmt), 'start': '0', 'end': decimal_text(current)})
    endpoints = [decimal_value(step[key]) for step in steps for key in ('start', 'end')]
    minimum, maximum = min(endpoints), max(endpoints)
    span = maximum - minimum or Decimal(1)
    # 仅几何比例允许舍入；金额、贡献及累计端点始终保留精确十进制字符串。
    with localcontext() as context:
        context.traps[Inexact] = False
        for step in steps:
            start, end = decimal_value(step['start']), decimal_value(step['end'])
            step['geometry'] = {'left': float((min(start, end) - minimum) / span),
                                'width': float(abs(end - start) / span)}
        zero = float(-minimum / span)
    return {'basis': 'LOCAL', 'steps': steps, 'minimum': decimal_text(minimum),
            'maximum': decimal_text(maximum), 'zero': zero}


def reference_tree(tree, references):
    """Keep operator precedence and fact identity, without cell expressions in UI data."""
    kind = tree[0]
    if kind == 'ref':
        if tree[1] not in references:
            return {'kind': 'unresolved', 'address': tree[1]}
        return {'kind': 'ref', 'factRef': references[tree[1]]}
    if kind == 'number': return {'kind': 'number', 'value': tree[1]}
    if kind == 'sum': return {'kind': 'sum', 'operands': [reference_tree(t, references) for t in tree[1]]}
    if kind == 'unary': return {'kind': 'unary', 'operator': tree[1], 'operand': reference_tree(tree[2], references)}
    return {'kind': 'binary', 'operator': tree[1], 'left': reference_tree(tree[2], references),
            'right': reference_tree(tree[3], references)}

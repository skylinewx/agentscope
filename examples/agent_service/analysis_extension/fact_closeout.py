"""Deterministic source-only delivery after review/repair exhaustion."""
import re
from collections import defaultdict
from decimal import Decimal

from .budget_dimensions import dimension_labels
from .business_tables import escape, text, STATES
from .business_tables import period_label, source_data_period
from .display_tables import display_facts, field_name, member_name
from .dimension_display import hidden_dimensions, visible_title
from .formatting import NUMERIC_TYPES, grouped_value


def _cohort_ranges(facts):
    """Compare unique organizations only within one returned measure, form and coordinate."""
    from .analysis_inputs import fact_roles
    from .budget_dimensions import SYSTEM_DIMENSIONS
    groups = defaultdict(lambda: defaultdict(dict))
    labels = {}
    for f in facts:
        dims = f['dimensions']
        org = dims.get('MD_ORG')
        if (not org or not f.get('bindingRef') or f.get('valueState') != 'PRESENT'
                or f.get('valueType', 'DECIMAL_STRING') not in NUMERIC_TYPES or not f.get('unit')):
            continue
        key = (f.get('cohortSource') or f.get('sourceContextId'), f['bindingRef'], f.get('sourceMeasureCode') or f.get('measureCode'),
               f['unit'], f.get('scale'), tuple(sorted((k,v) for k,v in dims.items() if k != 'MD_ORG')))
        names = f.get('dimensionNames') or {}
        caption = next((names[k] for k in dims if k not in SYSTEM_DIMENSIONS and names.get(k) and names[k] != dims[k]
                        and names[k] != '合计'), None)
        if caption:
            labels[key] = caption
        for role in fact_roles(f) & {'PRIMARY', 'REFERENCE'}:
            values = groups[key][role].setdefault(org, set())
            values.add(Decimal(str(f['value'])))
    result = []
    for key, roles in groups.items():
        if set(roles) != {'PRIMARY', 'REFERENCE'} or key not in labels or not key[0] or not key[2]:
            continue
        if any(len(v) != 1 for group in roles.values() for v in group.values()):
            continue
        parts = []
        for role, name in [('PRIMARY', '主体'), ('REFERENCE', '对照')]:
            amounts = [next(iter(v)) for v in roles[role].values()]
            parts.append(f'{name} {len(amounts)} 家，最低 {grouped_value(min(amounts))} {key[3]}，最高 {grouped_value(max(amounts))} {key[3]}，其中 {sum(v < 0 for v in amounts)} 家为负')
        result.append(f'按已返回的{labels[key]}逐家比较，' + '；'.join(parts) + '。')
    return result


def summarize(material, reason):
    from .analysis_inputs import fact_roles
    contexts = {key: context for group in material.get('contexts', []) for key, context in group.items()}
    facts = []
    for fact in material.get('facts', []):
        context = contexts.get(fact.get('contextRef', fact.get('sourceContextId')), {})
        hidden = hidden_dimensions(fact) | hidden_dimensions(context)
        dims = {**(context.get('effectiveDimensions') or {}), **(fact.get('effectiveDimensions') or {}),
                **(fact.get('dimensions') or {})}
        # The task's loading period is not the period of the returned cell.
        if data_period := source_data_period(fact):
            dims['DATATIME'] = data_period
        else:
            dims.pop('DATATIME', None)
        facts.append({**fact, 'formContext': {**context, **(fact.get('formContext') or {}),
                                              'dimensionLabels': {**(context.get('dimensionLabels') or {}),
                                                                  **(fact.get('dimensionLabels') or {})},
                                              'hiddenDimensionCodes': hidden},
                      'dimensions': dims, 'grain': fact.get('grain') or (context.get('grain') if fact.get('objectLabel') else []) or []})
    facts = display_facts(facts)
    units = defaultdict(set)
    def measure_scope(fact):
        return (fact.get('sourceContextId'), fact.get('bindingRef'), fact.get('sourceMeasureCode') or fact.get('measureCode'),
                fact['dimensions'].get('MD_CURRENCY'))
    for fact in facts:
        if fact.get('unit') and fact.get('scale') in (None, '1', 1) and all(measure_scope(fact)):
            units[measure_scope(fact)].add(fact['unit'])
    for fact in facts:
        if (not fact.get('unit') and fact.get('scale') in (None, '1', 1)
                and units.get(measure_scope(fact)) == {'元'}):
            fact['unit'] = '元'
    has_comparison = any('REFERENCE' in fact_roles(fact) for fact in facts)
    show_period = not facts or any('DATATIME' not in hidden_dimensions(fact) for fact in facts)
    def object_label(fact):
        if 'MD_ORG' in hidden_dimensions(fact):
            return fact.get('objectLabel', '') if fact['grain'] else ''
        return ((fact.get('dimensionNames') or {}).get('MD_ORG') or fact.get('objectLabel') or
                fact.get('objectId') or fact['dimensions'].get('MD_ORG', ''))
    show_object = not facts or any(object_label(fact) or 'MD_ORG' not in hidden_dimensions(fact) for fact in facts)
    columns = ([('用途', '---')] if has_comparison else []) + ([('对象', '---')] if show_object else [])
    columns += [('指标或标题', '---'), ('任务／表样', '---')]
    if show_period:
        columns.append(('数据时期', '---'))
    columns += [('其他维度', '---'), ('来源值', '---:'), ('单位', '---')]
    lines = ['本次分析尚未完成。']
    if facts:
        lines = ['已取得以下来源数据。本次分析或答复核对尚未完成，先列示已确认的来源值。',
                 '', '| ' + ' | '.join(col for col, _ in columns) + ' |',
                 '| ' + ' | '.join(align for _, align in columns) + ' |']
    refs = []
    if has_comparison:
        ranges = _cohort_ranges(facts)
        if ranges:
            lines[:1] = [*ranges, '', '下表列示对应的来源数据。']
    for fact in facts[:80]:
        context = fact['formContext']
        hidden = hidden_dimensions(fact)
        labels = dimension_labels(material.get('dimensionCatalog') or [], context=context)
        dims = fact['dimensions']
        names = fact.get('dimensionNames') or {}
        source_value = fact.get('value')
        if source_value is None:
            source_value = STATES.get(fact.get('valueState'), '状态未确认')
        elif fact.get('valueType', 'DECIMAL_STRING') in NUMERIC_TYPES:
            source_value = grouped_value(source_value)
        period = source_data_period(fact)
        values = [visible_title(fact) or fact.get('measureCode', ''),
                  ' / '.join(str(fact.get(k) or context[k]) for k in ('taskName', 'formName') if fact.get(k) or context.get(k))]
        if show_object:
            values.insert(0, object_label(fact))
        if show_period:
            period_name = period_label(period, names.get('DATATIME')) if period else '未返回'
            values.append('' if 'DATATIME' in hidden else period_name)
        shown_org = str(object_label(fact) or '').split(' / ')
        details = []
        for key in dims.keys() - hidden - {'DATATIME'}:
            field, member = field_name(labels, key), member_name(fact, key)
            if member == '名称待确认' or (key == 'MD_ORG' and member in shown_org):
                continue
            if field == '维度名称待确认':
                if member not in str(values):
                    details.append(member)
            else:
                details.append(f'{field}={member}')
        values.extend(['；'.join(sorted(details)), source_value, fact.get('unit') or ''])
        if has_comparison:
            labels = {'PRIMARY': '主体', 'REFERENCE': '对照', 'STRUCTURE': '结构证据'}
            values.insert(0, '、'.join(labels[role] for role in labels if role in fact_roles(fact)))
        lines.append('| ' + ' | '.join(escape(text(value)) for value in values) + ' |')
        if fact.get('factId'):
            refs.append(fact['factId'])
    if has_comparison:
        lines += ['', '主体与对照按各自范围列示，可以包含同一对象；展示行数不能相加作为总对象数，两个群体的金额也不能合并统计。']
    # Only deterministic formula checks are safe here. Unreviewed Python outputs,
    # draft paragraphs and reviewer claims are not promoted to verified results.
    checks = []
    by_ref = {fact.get('factId'): fact for fact in facts}
    for derived in material.get('computed', []):
        if derived.get('operator') != 'FORMULA_CHECK':
            continue
        from .formula_check_summary import summarize as formula_summary
        summary = derived.get('checkSummary') or formula_summary(derived.get('formulaTrace') or {})
        for item in summary.get('localResults', []):
            if item.get('status') not in ('MISMATCH', 'BLOCKED'):
                continue
            fact = by_ref.get(item['factRef'], {})
            label = ' / '.join(str(v) for v in (object_label(fact) if fact else '', visible_title(fact)) if v)
            statement = item['statement']
            if item['status'] == 'MISMATCH':
                statement = re.sub(r'(?<![\d.,])[+−-]?\d+(?:\.\d+)?(?![\d.,])', lambda m: grouped_value(m[0]), statement)
            checks.append((label or '已捕获公式', statement))
        if checks and derived.get('derivedId'):
            refs.append(derived['derivedId'])
    if checks:
        lines += ['', '已完成的本层公式核对：', '', '| 对象或指标 | 核对结果 |', '| --- | --- |']
        lines += ['| ' + escape(label) + ' | ' + escape(statement) + ' |' for label, statement in checks[:30]]
    omitted = material.get('omittedCount', 0) + max(0, len(facts) - 80)
    if omitted:
        lines += ['', f'本次答复有 {omitted} 条已保存材料未展开。']
    if not facts:
        lines += ['', '本次整理材料没有可直接列示的来源行；已有计算与完整明细仍保留。']
    lines += ['', '尚未完成：本题分析结论与交付核对。以上数据不代表分析已经通过验收。']
    return {'status': 'PARTIAL', 'semanticReview': 'NOT_REVIEWED', 'deliveryStatus': 'FACT_SUMMARY',
            'reason': reason, 'issues': [], 'answer': '\n'.join(lines), 'usedRefs': list(dict.fromkeys(refs)),
            'evidenceSummary': {'displayedFactCount': min(len(facts), 80), 'omittedRecordCount': omitted,
                                'basis': 'SOURCE_FACTS_AND_HOST_FORMULA_CHECKS'}}

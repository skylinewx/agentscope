"""A report figure for comparable budget and actual line items in one frozen scope."""
from collections import Counter
from decimal import localcontext
import re

from .business_dataset import table
from .formula_arithmetic import default_yuan_operand
from .formula_labels import short_caption
from .display_tables import member_name
from .formatting import number_text
from .models import decimal_text, decimal_value, digest, precise_sum


def attainment_basis(artifact, question):
    """Pair selected source values by their complete business coordinate before interpreting completion."""
    if not re.search(r'完成率|预算.{0,8}完成|完成.{0,4}预算|达成率', question or ''):
        return []
    pairs = {}
    contexts = {c['sourceContextId']: c for c in artifact.get('sourceContexts', []) if c.get('sourceContextId')}
    for f in artifact.get('facts', []):
        if not (f.get('formulaTarget') or f.get('batchId')) or f.get('inputRole') == 'STRUCTURE' or f.get('valueState') != 'PRESENT':
            continue
        scene = (f.get('dimensions') or {}).get('MD_SCENE')
        if scene not in ('BUDGET', 'ACTUAL'):
            continue
        key = comparison_coordinate(f, contexts)
        if key:
            pairs.setdefault(key, {}).setdefault(scene, []).append(f)
    results = []
    for sides in pairs.values():
        if set(sides) != {'BUDGET', 'ACTUAL'} or any(len({(f['value'], f.get('unit'), f.get('scale')) for f in rows}) != 1 for rows in sides.values()):
            continue
        budget, actual = sides['BUDGET'][0], sides['ACTUAL'][0]
        if ((budget.get('unit'), budget.get('scale')) != (actual.get('unit'), actual.get('scale'))
                and not (default_yuan_operand(budget, actual) or default_yuan_operand(actual, budget))):
            continue
        b, a = decimal_value(budget['value']), decimal_value(actual['value'])
        with localcontext() as ctx:
            ctx.prec = 48
            percent = format(100*a/b, '.2f') if b else None
        results.append({'indicator': short_caption(next(iter(budget.get('headers') or []), budget.get('measureCode', ''))),
                        'budgetRef': budget['factId'], 'actualRef': actual['factId'], 'budget': budget['value'],
                        'actual': actual['value'], 'completionPercent': percent})
    return results


def check_attainment_conclusion(basis, question, content):
    """A confirmed source budget settles the official comparison. Keep explicitly requested alternative bases."""
    if not basis or re.search(r'(?:两种|两套|不同|分别按|分别用).{0,10}(?:口径|基准|预算)|假如|假设', question):
        return
    from .models import AnalysisError
    for anchor in basis:
        name = anchor['indicator']
        if not name or name not in question or anchor['completionPercent'] is None:
            continue
        for statement in re.split(r'[。！？\n]', content):
            if (name in statement and re.search(r'(?:是否|能否|有无).{0,6}(?:完成|达成)(?:预算|目标)', statement)
                    and re.search(r'(?:取决于|视.{0,12}而定|尚[无不]法确定|无法判断)', statement)):
                raise AnalysisError('ATTAINMENT_BASIS_CONFLICT', f'{name}已有同口径预算与实际回执，预算完成率为 {anchor["completionPercent"]}%。明细复算可以解释差异，请用表列预算给出完成结论。',
                                    {'path': '/document', 'statement': statement.strip(), 'sourceBasis': anchor,
                                     'requiresSourceQuery': False})


def comparison_coordinate(fact, contexts):
    address = re.match(r'^([^\[\]]+)\[([^,\]]+)', fact.get('expression') or '')
    measure = (fact.get('modelCode'), fact.get('measureCode'))
    if address:
        if all(measure) and measure != address.groups():
            return None
        measure = address.groups()
    elif not all(measure):
        return None
    if not fact.get('bindingRef') or not fact.get('sourceContextId'):
        return None
    context_id = fact['sourceContextId']
    context = contexts.get(context_id, {})
    boundary = digest([context['source'], context['dataContext']]) if context.get('source') and context.get('dataContext') else context_id
    dimensions = tuple(sorted((k, v) for k, v in (fact.get('dimensions') or {}).items() if k != 'MD_SCENE'))
    return measure, fact['bindingRef'], boundary, fact.get('period'), dimensions


def _subjects(artifact, facts, contexts):
    scoped = artifact.get('scope', {}).get('inputGroups', [])
    groups = [g for g in scoped if g.get('role') in ('PRIMARY', 'REFERENCE')]
    selected = {ref for g in groups for ref in g.get('factRefs', [])}
    if scoped and (not any(g.get('role') == 'PRIMARY' for g in groups) or not selected
                   or not selected <= facts.keys() or any(not g.get('complete') or not g.get('factRefs') for g in groups)):
        return []
    traces = [v['formulaTrace'] for v in artifact.get('derivedValues', []) if v.get('operator') == 'FORMULA_CHECK'
              and (v.get('formulaTrace') or {}).get('targetFactRef') in facts and v['formulaTrace'].get('nodes')]
    if len(traces) == 2:
        roots = [facts[t['targetFactRef']] for t in traces]
        coordinate = comparison_coordinate(roots[0], contexts)
        # A batch root may identify the same subject as its prepared form cell.
        if (coordinate is not None and coordinate == comparison_coordinate(roots[1], contexts)
                and {(f.get('dimensions') or {}).get('MD_SCENE') for f in roots} == {'BUDGET', 'ACTUAL'}
                and (not groups or ({(facts[r].get('dimensions') or {}).get('MD_SCENE') for r in selected} == {'BUDGET', 'ACTUAL'}
                     and all(comparison_coordinate(facts[r], contexts) == coordinate for r in selected)))):
            selected = {node.get('factRef') for trace in traces for node in trace['nodes']}
    if selected:
        return [facts[ref] for ref in sorted(selected)] if selected <= facts.keys() else []
    return facts.values()


def variance_selection(artifact, facts, contexts):
    """Only one varying business dimension, with matching source, form, period and unit."""
    coordinates = {}
    boundary = None
    labelled = {}
    scenes = [(fact, (fact.get('dimensions') or {}).get('MD_SCENE')) for fact in _subjects(artifact, facts, contexts)
              if fact.get('inputRole') != 'STRUCTURE' and (fact.get('dimensions') or {}).get('MD_SCENE') in ('BUDGET', 'ACTUAL')]
    if len({scene for _, scene in scenes}) != 2:
        return None
    for fact, scene in scenes:
        key = comparison_coordinate(fact, contexts)
        if key is None or fact.get('valueType', 'DECIMAL_STRING') != 'DECIMAL_STRING':
            return None
        # DATATIME is already part of the complete row coordinate. Loading periods can differ between months.
        source = key[:-2] if dict(key[-1]).get('DATATIME') else key[:-1]
        if boundary is not None and source != boundary:
            return None
        boundary = source
        pair = coordinates.setdefault(key[-1], {})
        if scene in pair:
            return None
        pair[scene] = fact
        if fact.get('unit'):
            labelled[(fact['unit'], fact.get('scale'))] = fact
    if len(labelled) > 1 or sum(len(pair) == 2 for pair in coordinates.values()) < 2:
        return None
    dimensions = [dict(key) for key in coordinates]
    names = set(dimensions[0])
    if any(row.keys() != names for row in dimensions):
        return None
    varying = [name for name in names if len({row[name] for row in dimensions}) > 1]
    if len(varying) != 1 or varying[0] in ('MD_CURRENCY', 'MD_STAGE', 'MD_MGRVER'):
        return None
    from .dimension_display import hidden_dimensions
    if any(hidden_dimensions(fact).intersection((varying[0], 'MD_SCENE')) for fact, _ in scenes):
        return None
    if varying[0] == 'DATATIME':
        from .period_trends import period_code
        periods = {period_code(row['DATATIME']) for row in dimensions}
        if None in periods or len({p[4] for p in periods}) != 1:
            return None
    unit = next(iter(labelled.values()), {})
    if any(not fact.get('unit') and (not default_yuan_operand(fact, unit) if unit else fact.get('scale') not in (None, '1', 1))
           for pair in coordinates.values() for fact in pair.values()):
        return None
    if not any(len(pair) == 2 and all(f.get('valueState') == 'PRESENT' for f in pair.values())
               for pair in coordinates.values()):
        return None
    rows = [(dict(key)[varying[0]], pair.get('BUDGET'), pair.get('ACTUAL')) for key, pair in coordinates.items()]
    ids = sorted((b['factId'] if b else '', a['factId'] if a else '') for _, b, a in rows)
    return 'budget_variance_' + digest(ids)[:24], varying[0], unit.get('unit', ''), rows


def variance_dataset(selection, fmt=None):
    ref, dimension, unit, rows = selection
    labels = []
    for member, budget, actual in rows:
        subject = budget or actual
        names = [member_name(f, dimension) for f in (budget, actual) if f]
        name = next((candidate for candidate in names if candidate != '名称待确认'), names[0])
        if dimension == 'DATATIME':
            from .period_trends import axis_label
            name = axis_label(member, (subject.get('dimensionNames') or {}).get(dimension))
        labels.append(short_caption(name))
    repeats = Counter(labels)
    occurrence = Counter()
    records = []
    refs = set()
    for (member, budget, actual), label in zip(rows, labels):
        amounts = [f['value'] if f and f.get('valueState') == 'PRESENT' else None for f in (budget, actual)]
        delta = None
        if all(value is not None for value in amounts):
            delta = precise_sum([decimal_value(amounts[1]), decimal_value(amounts[0]).copy_negate()])
        signed = number_text(delta, fmt, grouping=True) if delta is not None else None
        if delta is not None and delta > 0:
            signed = '+' + signed
        sides = [f['factId'] if f else None for f in (budget, actual)]
        refs.update(key for key in sides if key)
        occurrence[label] += 1
        records.append((delta, {'factRef': 'variance_' + digest(sides)[:24],
            'objectLabel': label if repeats[label] == 1 else f'{label}（第{occurrence[label]}项）',
            'budget': amounts[0], 'actual': amounts[1], 'value': decimal_text(delta) if delta is not None else None,
            'display': signed, 'budgetState': budget['valueState'] if budget else 'NOT_QUERIED',
            'actualState': actual['valueState'] if actual else 'NOT_QUERIED',
            'budgetRef': sides[0], 'actualRef': sides[1]}))
    records.sort(key=lambda row: (row[0] is None, row[0].copy_abs().copy_negate() if row[0] is not None else 0,
                                  row[1]['objectLabel']))
    columns = [{'name': name, 'label': label, 'type': 'DECIMAL_STRING' if name in ('value', 'budget', 'actual') else 'STRING'}
               for name, label in (('factRef', '差异引用'), ('objectLabel', '项目'), ('budget', '预算数'), ('actual', '实际数'),
               ('value', '差异'), ('display', '展示值'), ('budgetState', '预算状态'), ('actualState', '实际状态'),
               ('budgetRef', '预算来源'), ('actualRef', '实际来源'))]
    data = table(columns, [record for _, record in records], ref=ref, kind='BUDGET_VARIANCE')
    data.update(unit=unit, valueRef=ref, inputRefs=sorted(refs), changedCount=sum(d is not None and d != 0 for d, _ in records),
                equalCount=sum(d == 0 for d, _ in records), missingCount=sum(d is None for d, _ in records))
    present = [(delta, row) for delta, row in records if delta is not None]
    if present:
        highest = max(delta for delta, _ in present)
        data['maximumDifference'] = {'value': decimal_text(highest), 'positive': highest > 0,
                                     'members': [row['objectLabel'] for delta, row in present if delta == highest]}
    return data, refs

"""Present captured relationships by subject without choosing a business explanation."""
import json

from .native_analysis import formula_check_summary


def direct_components(artifact, selection):
    """Return the selected root's immediate operands from its verified form trace."""
    from .allocation_evidence import same_budget_observation
    from .dimension_display import form_member_names
    facts = {f['factId']: f for f in artifact.get('facts', ())}
    batch_row = None
    if selection.get('batchId'):
        indices = selection.get('rowIndices')
        selected = [fact for fact in facts.values()
                    if selection.get('captureRef') in fact.get('captureRefs', ())
                    and fact.get('batchId') == selection['batchId']
                    and fact.get('stepId') == selection.get('stepId')
                    and fact.get('columnName') in selection.get('columnNames', ())
                    and (indices is None or fact.get('rowIndex') in indices)]
        if len(selected) != 1:
            return
        batch_row = selected[0]
    matches = []
    for value in artifact.get('derivedValues', ()):
        trace = value.get('formulaTrace') or {}
        root = facts.get(trace.get('targetFactRef'))
        if (not root or trace.get('structureComplete') is not True
                or selection.get('captureRef') not in root.get('captureRefs', ())):
            continue
        if batch_row is not None:
            if not root.get('cellKey') or not same_budget_observation(batch_row, root):
                continue
        elif (selection.get('observationId') != root.get('observationId')
              or root.get('cellKey') not in selection.get('cellKeys', ())):
            continue
        node = next((n for n in trace.get('nodes', ()) if n['factRef'] == root['factId']), {})
        children = [facts.get(edge.get('factRef')) for edge in node.get('dependencies', ())]
        if not children or not all(children):
            continue
        dimensions = root.get('dimensions') or {}
        varying = {k for child in children for k in dimensions.keys() | child['dimensions'].keys()
                   if dimensions.get(k) != child['dimensions'].get(k)}
        if len(varying) != 1 or varying & {'DATATIME', 'MD_SCENE', 'MD_ORG', 'MD_CURRENCY', 'MD_MGRVER', 'MD_STAGE'}:
            continue
        axis, = varying
        names = form_member_names(children, axis)
        if len(names) == len(children):
            matches.append((root, children, axis, names))
    return matches[0] if len(matches) == 1 else None


def referenced_components(turn, references):
    if len(references) != 1 or references[0]['use'] != 'FACTS':
        return
    ref = references[0]
    context = next((c for c in turn.state.get('businessContexts', ()) if c['contextRef'] == ref['contextRef']), {})
    if not context.get('analysisRef') or context.get('kind') != 'DELIVERED':
        return
    view = turn.service.store.get_source_view(turn.service.owner, ref['sourceRef'])
    if view['selection'].get('batchId') and view.get('rowCount') != 1:
        return
    artifact = turn.service.store.get_analysis(turn.service.owner, context['analysisRef'])
    subset = direct_components(artifact, view['selection'])
    if not subset:
        return
    root, children, axis, labels = subset
    return {'analysisRef': context['analysisRef'], 'sourceRef': ref['sourceRef'], 'rootFactRef': root['factId'],
            'count': len(children), 'form': root.get('formName'), 'headers': root.get('headers'),
            'dimensions': root['dimensions'], 'value': root.get('value'), 'unit': root.get('unit'),
            'items': [{'factRef': c['factId'], 'member': c['dimensions'][axis], 'name': labels[c['dimensions'][axis]],
                       'value': c.get('value'), 'unit': c.get('unit'), 'state': c['valueState']} for c in children]}


def composition_materials(artifact, limit=8, node_limit=24, character_limit=16000):
    facts = {fact['factId']: fact for fact in artifact.get('facts', [])}
    subjects, seen = [], set()
    for value in artifact.get('derivedValues', []):
        trace = value.get('formulaTrace') or {}
        target = facts.get(trace.get('targetFactRef'))
        if value.get('operator') != 'FORMULA_CHECK' or not target or target.get('inputRole', 'PRIMARY') != 'PRIMARY':
            continue
        if target['factId'] in seen:
            continue
        seen.add(target['factId'])
        nodes, limitations = [], []
        for node in trace.get('nodes', []):
            fact = facts.get(node['factRef'], {})
            local = node.get('localCheck') or {}
            dependencies = [dep['factRef'] for dep in node.get('dependencies', []) if dep.get('factRef')]
            nodes.append({'factRef': node['factRef'], 'headers': fact.get('headers', node.get('headers', [])),
                          **({'cellAddress': fact['cellAddress']} if node.get('expression') and fact.get('cellAddress') else {}),
                          'sourceValue': fact.get('value'), 'valueState': fact.get('valueState'), 'unit': fact.get('unit'),
                          'formulaStatus': fact.get('formulaStatus'), 'expression': node.get('expression'),
                          'dependencyRefs': dependencies, 'localCheck': local,
                          'boundary': node.get('boundary')})
            if local.get('status') in ('MISMATCH', 'BLOCKED') or fact.get('valueState') == 'NO_VALUE' or node.get('boundary'):
                limitations.append({'affectedFactRef': node['factRef'], 'localStatus': local.get('status'),
                                    'valueState': fact.get('valueState'), 'boundary': node.get('boundary'),
                                    'availableDependencyRefs': [ref for ref in dependencies if facts.get(ref, {}).get('valueState') == 'PRESENT']})
        subjects.append({'targetFactRef': target['factId'], 'calculationRef': value['derivedId'],
                         'objectId': target.get('objectId'), 'objectLabel': target.get('objectLabel'),
                         'context': {key: target.get(key) for key in ('bindingRef', 'period', 'observationId', 'dimensions')},
                         'checkSummary': formula_check_summary(trace), 'items': nodes[:node_limit],
                         'itemCount': len(nodes), 'complete': len(nodes) <= node_limit,
                         'limitations': limitations[:node_limit], 'limitationCount': len(limitations),
                         'detailRead': {'section': 'formulas', 'analysisRef': artifact['analysisRef'],
                                        'factRef': target['factId'], 'detail': 'full'}})
    result = {'subjects': subjects[:limit], 'subjectCount': len(subjects), 'complete': len(subjects) <= limit,
            'subjectReads': [item['detailRead'] for item in subjects[limit:limit + 20]],
            'nextRead': {'section': 'derived', 'analysisRef': artifact['analysisRef']},
            'boundary': '按真实公式关系组织已取得材料，不规定必写科目、章节或唯一成因。来源值、复算值和假设分开；缺口只限制受影响的节点，其他已知构成仍可分析。不要将相邻科目自动视为加总项，也不要为局部缺口重复查询已取得的数据。'}
    # Keep complete scalar values and references. If the brief is too large,
    # omit whole entries and offer the existing paginated inspection path.
    while len(json.dumps(result, ensure_ascii=False)) > character_limit:
        candidates = [(subject, key) for subject in result['subjects'] for key in ('items', 'limitations') if subject[key]]
        if candidates:
            subject, key = max(candidates, key=lambda pair: len(json.dumps(pair[0][pair[1]], ensure_ascii=False)))
            subject[key].pop()
            subject['complete'] = False
        elif result['subjectReads']:
            result['subjectReads'].pop()
        elif result['subjects']:
            result['subjects'].pop()
        else:
            break
        result['complete'] = False
    result['complete'] = result['complete'] and all(subject['complete'] for subject in result['subjects'])
    return result

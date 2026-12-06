"""按已解析的运行上下文组织审查资料；原始回执和业务数据均保持完整。"""
from copy import deepcopy
from .budget_dimensions import SYSTEM_DIMENSION_LABELS, dimension_labels, source_models


def business_query_projection(capture, receipt, source):
    """Use every verified business row once; native requests remain in the immutable capture.

    Call only after adapter validation. Do not apply to PREPARE_MATERIALS, whose formula evidence
    and calculation dependency graph require the original fact projection.
    """
    from .models import digest
    from .adapters.budget_scenario import formula_boundary, template_scenario
    data = receipt['data']
    contexts, facts = {}, []
    fallback_origins = {origin.get('originId') for origin in data.get('origins', [])
                        if formula_boundary(origin) and (origin.get('scenarioFallback') or {}).get('kind') == 'BUDGET_CELL_SCENARIO_OVERRIDE'
                        and origin['scenarioFallback'].get('formulaStatus') == 'NO_TARGET_CELL'}
    budget_anchors = {origin.get('originId') for origin in data.get('origins', []) if template_scenario(origin)}
    def target(value):
        return {key: deepcopy(value[key]) for key in
                ('taskCode', 'formCode', 'organizationCategory') if key in value}
    for result in data.get('resultSets', []):
        actual = result.get('context', {})
        context = {key: deepcopy(actual[key]) for key in
                   ('taskName', 'formName', 'period', 'periodResolution', 'effectiveDimensions', 'dataPeriodSelection',
                    'hiddenDimensionCodes') if key in actual}
        context['target'] = target(actual.get('target', {}))
        context.update({key: deepcopy(result[key]) for key in
                        ('targetId', 'interpretationId', 'resolvedTerms', 'resolvedTitleTerms', 'grain') if key in result})
        rows = result.get('rows', [])
        labels = dimension_labels(data.get('dimensionCatalog') or [], models=source_models(rows), context=actual)
        used = set(actual.get('effectiveDimensions') or {})
        used.update(code for row in rows for code in row.get('dimensions', {}))
        named = {code: labels[code] for code in sorted(used) if code in labels and labels[code] != SYSTEM_DIMENSION_LABELS.get(code)}
        if named:
            context['dimensionLabels'] = named
        context_ref = digest(context)[:24]
        contexts[context_ref] = context
        for row in rows:
            fact = {key: deepcopy(row[key]) for key in
                    ('factId', 'title', 'objectLabel', 'measureCode', 'dimensions', 'dimensionNames', 'dataPeriod',
                     'value', 'valueType', 'valueState', 'unit', 'unitBasis', 'originRefs') if key in row}
            if row.get('originRefs') and set(row['originRefs']) <= fallback_origins:
                fact['formulaStatus'] = 'NO_TARGET_CELL'
            if row.get('originRefs') and set(row['originRefs']) <= budget_anchors:
                fact.update(formulaStatus='NOT_CAPTURED', formulaTemplateScenario='BUDGET', scenarioAnchor='BUDGET')
            facts.append({**fact, 'contextRef': context_ref})
    source = deepcopy(source)
    business = source.get('businessQuery', {})
    # The contexts and facts above cover these two duplicated projections, including NULL/NOT_LOADED.
    business.pop('presentValueGroups', None)
    business.pop('resultSetCatalog', None)
    business['requestedTargets'] = deepcopy(data.get('targets', []))
    if data.get('presentation'):
        business['verifiedPresentation'] = deepcopy(data['presentation'])
    runtime_contexts = {}
    for query in source.get('batchQueries', []):
        scope = query.get('requestedScope', {})
        query['metricCount'] = len(scope.pop('metrics', []))
        for result in query.get('results', []):
            metrics = result.pop('metricContexts', [])
            # Keep each metric's selected conditions, task and period. Omit transport/session
            # identifiers and reusable tool selectors, which do not change the answer's scope.
            result['metricContexts'] = []
            for metric in metrics:
                actual = metric.get('context', {})
                runtime_context = {key: deepcopy(actual.get(key)) for key in ('period', 'effectiveDimensions')}
                runtime_context['target'] = target(actual.get('target', {}))
                runtime_context.update({key: metric.get(key) for key in ('taskName', 'formName')})
                context_ref = digest(runtime_context)[:24]
                runtime_contexts[context_ref] = runtime_context
                result['metricContexts'].append({**{key: deepcopy(metric[key]) for key in
                    ('name', 'measureCode', 'selectedDimensions', 'selectionCellKey') if key in metric},
                    'runtimeContextRef': context_ref})
    source['runtimeContexts'] = runtime_contexts
    source['projection'] = {'kind': 'VERIFIED_BUSINESS_ROWS', 'rowCount': len(facts),
                            'readTool': 'QueryResultRead',
                            'nativeRead': {'captureRef': capture['captureRef'], 'pointer': '/data'},
                            'boundary': '全部业务行、类型、空值状态和执行失败均保留；原生数据及定位参数已校验并完整保存。'}
    source['businessTableView'] = business_table_view(receipt)
    return contexts, facts, source


def compared_source_forms(evidence):
    """Identify distinct business forms that contributed observed values to a single receipt."""
    compared = []
    for entry in evidence.get('sources', []):
        info = entry.get('source') or {}
        if info.get('projection', {}).get('kind') != 'VERIFIED_BUSINESS_ROWS':
            continue
        forms = {}
        contexts = entry.get('contexts') or {}
        observed = {fact.get('contextRef') for fact in entry.get('facts', []) if fact.get('valueState') == 'PRESENT'}
        for ref, context in contexts.items():
            target = context.get('target') or {}
            code = target.get('formCode')
            name = context.get('formName')
            if ref in observed and code and name:
                forms[code] = (context.get('taskName') or '', name)
        if len({name for _, name in forms.values()}) > 1:
            for form in forms.values():
                if form not in compared:
                    compared.append(form)
    return [{'taskName': task, 'formName': name} for task, name in compared]


def business_table_view(receipt):
    """One complete business presentation for query, empty closeout and review."""
    from .business_tables import build_tables, state_markdown, catalog
    from .single_value_presentation import source_name
    from .display_tables import aligned_filter_view, public_query_markdown
    tables = build_tables(receipt)
    definitions = catalog(tables)
    single = bool(tables) and tables[0].single_value_target is not None
    if single:
        for table, definition in zip(tables, definitions):
            definition['sourceName'] = source_name(table)
            if table.rows:
                definition['rowRef'] = table.rows[0]['id']
    locations = {}
    for table in tables:
        for fact, places in table.locations.items():
            locations.setdefault(fact, []).extend(places)
    view = {
        'tables': definitions, 'factLocations': locations,
        'allFactsIncluded': sum(len(t.facts) for t in tables) == sum(
            len(result.get('rows', [])) for result in receipt.get('data', {}).get('resultSets', []))}
    data = receipt.get('data') or {}
    order = data.get('presentation') or {}
    proofs = order.get('resultSets') or []
    if (receipt.get('status') == 'SUCCEEDED' and data.get('purpose') == 'QUERY' and data.get('complete') is True
            and order.get('verified') is True and order.get('scope') == 'EACH_RESULT_SET'
            and order.get('valueOrder') in ('ASC', 'DESC') and len(proofs) == len(tables) > 1):
        by_id = {item['resultSetId']: item for item in proofs}
        for table in tables:
            proof = by_id.pop(table.set_id, {})
            displayed = [fact['factId'] for row in table.rows for fact in row['cells'].values()]
            if (len(table.columns) != 1 or len(displayed) != len(table.rows)
                    or proof.get('rowCount') != len(displayed) or proof.get('orderedFactIds') != displayed):
                break
        else:
            if not by_id:
                view['completeRankedLists'] = True
    # These complete presentations can be delivered verbatim. Other review
    # packets keep the addressable source rows and their loading context.
    if single or view.get('completeRankedLists') or not any(f.get('valueState') == 'PRESENT' for t in tables for f in t.facts):
        aligned = aligned_filter_view(data, tables)
        view['markdown'] = state_markdown(receipt, aligned=bool(aligned)) + '\n\n' + public_query_markdown(tables, aligned)
    else:
        view['markdown'] = state_markdown(receipt) + '\n\n' + '\n\n'.join(t.markdown() for t in tables)
    return view


def ranked_list_source(evidence):
    """Offer a complete native answer only when one unambiguous business receipt supplies the data."""
    if evidence.get('pythonRuns') or evidence.get('referencedCalculations') or evidence.get('referencedComponents'):
        return None
    sources = [s for s in evidence.get('sources', []) if (s.get('facts') or s.get('factRows')
               or any(s.get('source', {}).get(key) for key in ('businessTableView', 'gridFiles', 'batchQueries')))]
    if len(sources) == 1 and sources[0].get('captureRef'):
        view = sources[0].get('source', {}).get('businessTableView') or {}
        if view.get('completeRankedLists') and view.get('allFactsIncluded') and view.get('markdown'):
            return sources[0]
    return None


def markdown_review_material(value):
    """Only the model wire changes; validation, hashes and follow-up use full facts."""
    value = deepcopy(value)
    evidence = value.get('evidence', {})
    for item in evidence.get('sources', []):
        source = item.get('source', {})
        view = source.get('businessTableView')
        if not view or not view.get('allFactsIncluded'):
            continue
        item['businessTables'] = view['markdown']
        item['factReferences'] = [[fact, ';'.join(f"{p['tableRef']}.{p['rowRef']}.{p['columnRef']}" for p in places)]
                                  for fact, places in view['factLocations'].items()]
        item['tableDefinitions'] = view['tables']
        item['factCount'] = len(view['factLocations'])
        item['executionScopes'] = [{key: deepcopy(context[key]) for key in
            ('taskName', 'formName', 'period', 'targetId', 'interpretationId') if key in context}
            for context in item.get('contexts', {}).values()]
        for field in ('facts', 'factRows', 'factFields', 'contexts'):
            item.pop(field, None)
        item['source'] = {key: source[key] for key in ('status', 'error', 'completeness', 'resumeRef', 'projection') if key in source}
        # The original requested semantics and period selection are review inputs,
        # not expendable transport detail. Keep them once, without native rows.
        business = source.get('businessQuery', {})
        item['source']['businessQuery'] = {key: deepcopy(business[key]) for key in
            ('question', 'purpose', 'selection', 'complete', 'requestedTargets', 'verifiedPresentation', 'failureSummary', 'unresolvedGroups', 'valueFilter') if key in business}
        item['source']['verification'] = '原生请求、结果、来源及范围已通过现有程序校验；本表保留全部业务事实。审查仍核对原问题、答复、口径、异常及计算。'
    return value


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


def focus_query_metadata(evidence):
    """已确定任务/表样后，只带相关定义；未取数的候选澄清仍保留完整候选。"""
    anchors, identities = [], set()
    for run in evidence.get('pythonRuns', []):
        for source in run.get('fileInputs', []):
            context = source.get('context', {})
            if context.get('target'):
                anchors.append(context['target'])
                identities.update(_strings(context.get('effectiveDimensions', {})))
        # 文件条件不只在表外维度中：保留实际读集涉及的产品、期间、渠道等身份定义。
        from .query_result_evidence import source_cells
        for data in run.get('sourceData', []):
            if not isinstance(data, dict) or 'rows' not in data or 'columns' not in data:
                continue
            for cell in source_cells(data):
                identities.update(_strings(cell.get('dimensions', {})))
                identities.update(_strings(cell.get('measureCode')))
    for source in evidence.get('sources', []):
        for fact in source.get('facts', []):
            identities.update(_strings({key: fact.get(key) for key in
                              ('objectId', 'sourceObjectId', 'bindingRef', 'measureCode', 'dimensions')}))
    if not anchors:
        return
    for anchor in anchors:
        identities.update(_strings(anchor))
    # 单字符类型标识可能出现在所有任务中，不是可靠实体身份。
    identities = {value for value in identities if len(value) > 1}
    retained, omitted = 0, 0
    for source in evidence.get('sources', []):
        entities = source.get('entities', [])
        if not entities:
            continue
        selected = [entity for entity in entities if identities.intersection(_strings(entity))]
        removed = len(entities) - len(selected)
        retained += len(selected)
        omitted += removed
        if removed:
            source['entities'] = selected
            source['definitionProjection'] = {
                'originalCount': len(entities), 'retainedCount': len(selected),
                'omittedCount': removed, 'reason': '与已选运行对象无关的发现定义不进入本次核对',
                'read': {'captureRef': source['captureRef'], 'pointer': ''},
                'boundary': '仅省略发现定义；没有删减查询事实、计算读集、失败诊断或用户要求的业务成员。'}
    evidence['materialSelection'] = {'basis': 'RESOLVED_RUNTIME_CONTEXT', 'targets': deepcopy(anchors),
                                     'retainedDefinitionCount': retained, 'omittedDefinitionCount': omitted}
    if omitted:
        evidence['scope'] = 'all captured facts and actual calculation reads; discovery definitions projected to resolved runtime identities'


def failure_summary(failure):
    """保留错误及根因，重试代码、完整请求和恢复说明留在执行日志中按需读取。"""
    result = {key: deepcopy(failure[key]) for key in ('tool', 'state', 'callId', 'captureRef') if key in failure}
    error = failure.get('error')
    if isinstance(error, dict):
        result['error'] = {key: deepcopy(error[key]) for key in ('code', 'message', 'cause', 'rootCause') if key in error}
        details = error.get('details')
        if isinstance(details, dict):
            result['error']['details'] = {key: deepcopy(details[key]) for key in
                ('exceptionType', 'rootCause', 'cause', 'sourceCode', 'sourceMessage', 'path',
                 'missingFields', 'missingFactRefs', 'missingObjectIds', 'requiresSourceQuery') if key in details}
    elif error is not None:
        result['error'] = deepcopy(error)
    return result

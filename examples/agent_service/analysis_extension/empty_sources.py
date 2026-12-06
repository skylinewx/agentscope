"""A committed empty result is a selected input, not an absent selection."""
from copy import deepcopy
import re
from .models import AnalysisError, digest


def is_empty_result(receipt, item):
    from .query_empty_result import completed_result_set
    return item.get('rows') == [] and completed_result_set(receipt, item)


def result(capture, selection):
    from .adapters.budget_v2 import receipt_from_capture
    receipt = receipt_from_capture(capture)
    data = receipt.get('data', {})
    matches = [item for item in data.get('resultSets', [])
               if item.get('resultSetId') == selection.get('resultSetId')]
    if len(matches) != 1 or not is_empty_result(receipt, matches[0]):
        raise AnalysisError('EMPTY_SOURCE_INVALID', '该结果集须有已执行完整且返回零行的来源回执。')
    return receipt, matches[0]


def candidates(capture, receipt):
    return [{'captureRef': capture['captureRef'], 'resultSetId': item['resultSetId'],
             'candidateRef': 'subject_' + digest([capture['captureRef'], item['resultSetId']])[:24],
             'rowCount': 0, 'grain': item.get('grain', [])}
             for item in receipt.get('data', {}).get('resultSets', []) if is_empty_result(receipt, item)]


def monthly_empty_reads(capture_ref, data, item):
    """Keep the scope of successful empty monthly reads, independently of any plan."""
    if item.get('rows') != [] or data.get('valueFilter'):
        return []
    ctx = item.get('context') or {}
    binding = (ctx.get('target') or {}).get('formBindingKey')
    if not binding:
        return []
    reads = []
    from .adapters.budget_batch import tables
    for _, batch, _ in tables({'data': data}):
        native = batch.get('data') or {}
        request = batch.get('request') or {}
        if (batch.get('disposition') != 'SUCCEEDED' or not batch.get('batchId')
                or any(request.get(k) for k in ('resultWhere', 'valueFilter', 'aggregation'))):
            continue
        for metric in batch.get('metrics', []):
            origin = metric.get('context') or {}
            if any(origin.get(k) != ctx.get(k) for k in ('baseContext', 'target', 'period', 'effectiveDimensions', 'requestedDimensions')):
                continue
            if not metric.get('measureCode'):
                continue
            groups = []
            if isinstance(native.get('cellResults'), list):
                targets = {t['targetRef']: t for t in request.get('cellTargets', []) if t.get('targetRef')}
                for row in native['cellResults']:
                    target = targets.get(row.get('targetRef'), {})
                    coords = row.get('dimensions') or {}
                    if (target.get('metric') == row.get('metric') == metric.get('name') and metric.get('name')
                            and coords == target.get('dimensions') and row.get('value') is None
                            and row.get('valueState') in ('NO_DATA', 'NULL_VALUE', 'NULL')):
                        groups.append((coords, [coords.get('DATATIME')]))
            elif native.get('rows') == [] and native.get('rowCount') == 0:
                axes = [*request.get('batchDimensions', []), *(native.get('rangeSummary') or {}).get('dimensions', [])]
                if any(not isinstance(axis, dict) or axis.get('dimCode') != 'DATATIME' for axis in axes):
                    continue
                coords = {**(origin.get('effectiveDimensions') or {}), **(metric.get('selectedDimensions') or {})}
                dates = [p for axis in native.get('resolvedPeriods', []) if axis.get('dimCode') == 'DATATIME' for p in axis.get('values', [])]
                groups.append((coords, dates if axes or dates else [coords.get('DATATIME')]))
            for coords, dates in groups:
                if not coords.get('MD_SCENE'):
                    continue
                periods = sorted({p for p in dates if isinstance(p, str) and re.fullmatch(r'\d{4}Y00(?:0[1-9]|1[0-2])', p)})
                if periods:
                    reads.append({'bindingRef': binding, 'measureCode': metric['measureCode'], 'scene': coords['MD_SCENE'],
                                  'dimensions': {k:v for k,v in coords.items() if k not in ('DATATIME','MD_SCENE')},
                                  'periods': periods, 'sourceRef': '/'.join((capture_ref, item['resultSetId'], batch['batchId']))})
    return reads


def allocation_empty_reads(service, artifact):
    reads = []
    for scope in artifact.get('scope', {}).get('sourceScopes', []):
        if 'monthlyEmptyReads' in scope:
            reads.extend(scope['monthlyEmptyReads'])
        elif scope.get('emptyContext') and scope.get('captureRef') in artifact.get('captureRefs', ()):
            # Recheck an old frozen empty selection against its original receipt.
            capture = service.store.get_capture(service.owner, scope['captureRef'])
            receipt, item = result(capture, scope)
            reads.extend(monthly_empty_reads(scope['captureRef'], receipt['data'], item))
    return reads


def adapt(capture, selection, scope):
    from .adapters.budget_v2 import budget_source_context
    from .budget_dimensions import dimension_labels, loading_names_for_empty_results
    from .business_tables import empty_filter_context
    from .sources import combined_context
    receipt, item = result(capture, selection)
    context = budget_source_context(capture, receipt)
    selected = receipt['data']['resultSets']
    empty = loading_names_for_empty_results(selected)[selected.index(item)]
    empty = empty_filter_context(receipt['data'], item, empty)
    labels = dimension_labels(receipt['data'].get('dimensionCatalog') or [], models=[empty['modelCode']] if empty.get('modelCode') else [], context=empty)
    display = {key: deepcopy(empty[key]) for key in ('taskName', 'formName', 'period', 'executionPeriod', 'effectiveDimensions', 'dimensionNames',
                                                     'filterRanges', 'queriedDataPeriods', 'dataPeriodSelection')
               if key in empty}
    display['dimensionLabels'] = {key: labels[key] for key in set(display.get('effectiveDimensions', {})) | set(display.get('filterRanges', {})) if key in labels}
    reads = monthly_empty_reads(capture['captureRef'], receipt['data'], item)
    return {'facts': [], 'sourceContexts': [context], 'context': combined_context([context]),
            'scope': {**deepcopy(scope), 'members': [], 'referenceMembers': [],
                'sourceScopes': [{'captureRef': capture['captureRef'], 'resultSetId': item['resultSetId'],
                                  'returnedRowCount': 0, 'selectedRowCount': 0, 'inputRole': selection.get('role'),
                                  'emptyContext': display, 'label': item.get('label'),
                                  'monthlyEmptyReads': reads}],
                'selectedDataComplete': True, 'sourcePagesComplete': receipt.get('status') == 'SUCCEEDED' and receipt['data'].get('complete') is True,
                'populationComplete': True, 'coverage': 'COMPLETE', 'periodCoverage': [],
                'pendingMembers': [], 'pendingReferenceMembers': [], 'observedMembers': [],
                'observedReferenceMembers': [], 'semanticCompleteness': 'UNVERIFIED',
                'scopeId': 'scope_' + digest(selection)[:24]}}

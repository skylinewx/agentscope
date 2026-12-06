"""Apply the ontology receipt's display decision without changing a fact's identity."""


def hidden_dimensions(item):
    context = item.get('formContext')
    if not isinstance(context, dict):
        context = item
    codes = context.get('hiddenDimensionCodes')
    return frozenset(code for code in codes if isinstance(code, str)) if isinstance(codes, (list, tuple, set, frozenset)) else frozenset()


def visible_headers(fact):
    headers = fact.get('headers') or []
    hidden = hidden_dimensions(fact)
    if not hidden:
        return list(headers)
    dims = fact.get('dimensions') or {}
    names = fact.get('dimensionNames') or {}
    omitted = {str(value) for dim in hidden for value in (dims.get(dim), names.get(dim)) if value}
    visible = {str(value) for dim in dims.keys() - hidden for value in (dims[dim], names.get(dim)) if value}
    excluded = {v.strip() for v in omitted} - {v.strip() for v in visible}
    return [label for label in headers if str(label).strip() not in excluded]


def form_member_names(rows, dimension):
    """Read the header that uniquely varies with the member in one business slice."""
    names, coordinates, headers = {}, set(), {}
    for row in rows:
        dims = row.get('dimensions') or {}
        member = dims.get(dimension)
        if not member:
            continue
        names[member] = (row.get('dimensionNames') or {}).get(dimension) or names.get(member, member)
        coordinates.add((row.get('bindingRef'), row.get('sourceMeasureCode') or row.get('measureCode'),
                         tuple(sorted((k,v) for k,v in dims.items() if k != dimension))))
        headers.setdefault(member, set()).add(tuple(str(h).strip() for h in row.get('headers', [])))
    if len(coordinates) != 1 or len(names) < 2 or any(len(v) != 1 for v in headers.values()):
        return names
    headings = {m: next(iter(v)) for m,v in headers.items()}
    if len({len(v) for v in headings.values()}) != 1:
        return names
    positions = [i for i, values in enumerate(zip(*headings.values())) if len(set(values)) > 1]
    if len(positions) == 1:
        captions = {m:v[positions[0]] for m,v in headings.items()}
        if all(captions.values()) and len(set(captions.values())) == len(captions):
            return {m:captions[m] if name == m else name for m,name in names.items()}
    return names


def inspect_record(record, member_dimension=None):
    """Expose discovery samples without changing the saved or executable coordinates."""
    hidden = hidden_dimensions(record)
    if not hidden:
        return record

    def project(entry):
        result = dict(entry)
        for key in ('dimensions', 'dimensionNames', 'effectiveDimensions', 'requestedDimensions',
                    'resolvedDimensions', 'dimensionModels', 'dimensionOrigins', 'dimensionLabels'):
            if isinstance(result.get(key), dict):
                result[key] = {dimension: value for dimension, value in result[key].items() if dimension not in hidden}
        for key in ('hiddenDimensionCodes', 'expression', 'cellExp'):
            result.pop(key, None)
        if 'DATATIME' in hidden:
            for key in ('period', 'executionPeriod', 'dataPeriod', 'selectionDataPeriod', 'periodResolution', 'periodExpression'):
                result.pop(key, None)
        return result

    visible = project(record)
    if isinstance(record.get('formContext'), dict):
        visible['formContext'] = project(record['formContext'])
    if record.get('headers') or record.get('title'):
        from .formula_labels import is_period_heading
        if 'headers' in record:
            visible['headers'] = [h for h in visible_headers(record)
                                  if 'DATATIME' not in hidden or not is_period_heading(h, record)]
        if 'title' in record:
            visible['title'] = visible_title(record)
    if isinstance(record.get('grain'), list):
        visible['grain'] = [dimension for dimension in record['grain'] if not isinstance(dimension, str) or dimension not in hidden]
    if member_dimension in hidden or (record.get('grain') and not visible.get('grain')):
        for key in ('objectId', 'objectLabel', 'objectModelCode', 'objectLabelCaptureRefs'):
            visible.pop(key, None)
    return visible


def visible_title(fact):
    """Render the source's header components, including derivative query titles."""
    from .business_tables import actual_headers, period_label, source_data_period
    from .formula_labels import is_period_heading
    parts = fact.get('headers') or str(fact.get('title') or '').split('_')
    cell = {**fact, 'headers': visible_headers({**fact, 'headers': parts})}
    period = source_data_period(cell)
    labels = []
    for raw in actual_headers(cell, period):
        label = str(raw).strip()
        if is_period_heading(label, cell):
            label = period_label(period) if period and 'DATATIME' not in hidden_dimensions(cell) else ''
        if label:
            labels.append(label)
    return ' / '.join(labels)

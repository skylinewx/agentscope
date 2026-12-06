"""Repair the reviewer's own output against the same frozen material."""
from contextvars import ContextVar
from copy import deepcopy
import json

from agentscope.exception import StructuredOutputError
from jsonschema import ValidationError

from .models import AnalysisError


output_correction = ContextVar('review_output_correction', default=None)


class ReviewOutputUnavailable(AnalysisError):
    def __init__(self, limit):
        super().__init__('REVIEW_UNAVAILABLE', f'审查意见经过 {limit} 次格式修正仍未通过校验，当前材料与已完成阶段已保留。',
                         {'failureKind': 'REVIEW_OUTPUT_INVALID', 'requiresBuild': False, 'outputRepairLimit': limit})


def correction_for(error, diagnostic, previous):
    if isinstance(error, AnalysisError) and error.code == 'REVIEW_COVERAGE_INVALID':
        details = error.details or {}
        feedback = str(error)
    elif isinstance(error, ValidationError):
        details = {}
        feedback = f'字段 {error.json_path} 未满足输出约定 {error.validator}。'
    elif diagnostic.get('failureKind') == 'structured_output' or isinstance(error, StructuredOutputError):
        details = {}
        feedback = '模型回复未生成符合约定的结构化审查意见。'
        cause = error.__cause__
        if isinstance(cause, ValidationError):
            feedback = f'字段 {cause.json_path} 未满足 {cause.validator} 约束。请按该条可用位置和剩余额度填写。'
    else:
        return None
    correction = dict(previous or {})
    if (details.get('missingObjectives') or details.get('coverageIndexes')) and hasattr(error, 'wire_verdict'):
        correction = {'verdict': error.wire_verdict}
        if details.get('missingObjectives'):
            correction['missingObjectives'] = details['missingObjectives']
        if details.get('coverageIndexes'):
            correction.update(indexes=details['coverageIndexes'], invalidPositions=error.invalid_positions,
                              formulaRefsByIndex=details.get('formulaRefsByIndex', {}))
    elif getattr(error, 'requires_full_review', False):
        correction = {}
    correction['message'] = feedback
    return correction


def retained_refs(correction, index):
    invalid = set(correction['invalidPositions'][index])
    refs = correction['verdict']['coverage'][index]['evidenceRefs']
    return list(dict.fromkeys(ref for pos, ref in enumerate(refs) if pos not in invalid))


def coverage_overflow(verdict, schema):
    """Only isolate a length error when the rest of the complete verdict is valid."""
    from jsonschema import validate
    if ('coverage' not in schema.get('properties', {}) or not isinstance(verdict, dict)
            or not isinstance(verdict.get('coverage'), list)):
        return None
    limit = schema['properties']['coverage']['items']['properties']['evidenceRefs']['maxItems']
    check = deepcopy(verdict)
    positions = {}
    for index, row in enumerate(check.get('coverage') or []):
        refs = row.get('evidenceRefs') if isinstance(row, dict) else None
        if isinstance(refs, list) and len(refs) > limit and all(isinstance(ref, str) for ref in refs):
            positions[index] = list(range(len(refs)))
            row['evidenceRefs'] = []
    if not positions:
        return None
    try:
        validate(check, schema)
    except ValidationError:
        return None
    error = AnalysisError('REVIEW_COVERAGE_INVALID', f'每项最多引用 {limit} 个位置；请选择足以支持原判断的代表位置。',
                          {'coverageIndexes': list(positions)})
    error.wire_verdict, error.invalid_positions = verdict, positions
    return error


def initial_review_schema(schema, request):
    """Keep a parsed verdict available when only its citation count needs correction.

    The SDK otherwise discards the parsed object on maxItems and repeats the
    entire model request. The host immediately validates the canonical contract.
    """
    transport = deepcopy(schema)
    coverage = transport['properties']['coverage']
    fields = coverage['items']['properties']
    # Calculation packets and historical documents may have no business-objective directory.
    # Unnumbered judgments remain available for general requirements in every stage.
    from .readable_material import restore_material
    material = restore_material(request.material) if request.material.get('materialFormat') else request.material
    numbers = [obj['number'] for obj in material.get('objectiveCoverage') or []]
    if numbers:
        fields['objective']['enum'] = numbers
    else:
        fields.pop('objective')
        coverage['description'] = '本份材料没有编号的业务对象。逐项判断本阶段的核对要求，填写依据和位置。'
    refs = fields['evidenceRefs']
    limit = refs.pop('maxItems')
    refs['description'] = f'每项最多 {limit} 个实际位置，通常一两个即可；仅依据正文时填空数组。'
    samples = []
    for prefix in ('表', '结果', 'Python脚本'):
        example = next((label for label in request.wire_references if label.startswith(prefix)), None)
        if example:
            samples.append(example)
    if samples:
        refs['description'] += '引用请沿用材料中标明的位置，例如' + '、'.join(samples) + '。'
    return transport


def correction_request(request, schema):
    correction = output_correction.get()
    if not correction:
        return request.markdown, schema
    note = '\n\n## 纠正本次审查的输出\n' + correction['message']
    supplement = {}
    if missing := correction.get('missingObjectives'):
        properties = {}
        for number, refs in missing.items():
            row = deepcopy(schema['properties']['coverage']['items'])
            # The object key identifies the objective, including for a SOURCE_LIMITED judgment.
            row['properties'].pop('objective')
            locations = [key for key, ref in request.wire_references.items() if ref in refs]
            row['description'] = '复核目标 ' + number + '。该目标的构成依据位置为 ' + '、'.join(locations)
            properties[number] = row
        supplement = {'objectives': {'type': 'object', 'properties': properties, 'required': list(properties),
                                     'additionalProperties': False}, 'issues': schema['properties']['issues']}
        note += ('\n原审查意见已保留。请根据本份完整材料逐项补审列出的对象。在 objectives 按编号给出自己的判断，'
                 '发现实质遗漏时在 issues 提出。若全文影响了原有判断，可返回 reassess=true 重新审查。')
        if 'indexes' not in correction:
            return request.markdown + note, repair_schema(supplement, allow_reassessment=True)
    if 'indexes' not in correction:
        return request.markdown + note + ' 请依据同一份材料，按原约定返回完整审查意见。', schema
    from .review_reference_index import reference_index, numbered_locations
    locations = numbered_locations(request)
    limit = schema['properties']['coverage']['items']['properties']['evidenceRefs']['maxItems']
    props = {}
    rows = []
    for index in correction['indexes']:
        item = correction['verdict']['coverage'][index]
        kept = retained_refs(correction, index)
        remaining = max(0, limit - len(kept))
        position = {'type': 'integer', 'minimum': 1, 'maximum': len(locations)} if locations else {'type': 'string'}
        required_refs = set(correction.get('formulaRefsByIndex', {}).get(index, ()))
        eligible = [n for n, label in enumerate(locations, 1) if request.wire_references[label] in required_refs]
        if required_refs:
            # Old saved reviews can lack wire aliases for their structured source identities.
            options = eligible or sorted(required_refs)
            props[str(index)] = {'type': 'array', 'items': {'enum': options}, 'minItems': 1,
                                 'maxItems': min(remaining, len(options)), 'uniqueItems': True}
        else:
            props[str(index)] = {'type': 'array', 'items': position, 'uniqueItems': True, 'maxItems': remaining}
        rows.append({'条目': index, '要求': item['requirement'], '判断': item['status'], '位置': item['location'],
                     '已保留': kept, '待纠正': [item['evidenceRefs'][i] for i in correction['invalidPositions'][index]],
                     '至少需补': props[str(index)].get('minItems', 0), '最多可补': props[str(index)]['maxItems']})
        if required_refs:
            rows[-1]['该目标可选的构成依据'] = ({str(n): locations[n - 1] for n in eligible}
                                          if eligible else sorted(required_refs))
    coordinate = '在数组中只填“引用号”对应的整数。' if locations else '按本份历史材料里的实际引用填写。'
    note += ('\n仅核对列出的条目，原判断和有效引用已保留。' + coordinate
             + '逐条遵守下方的引用数量范围。至少需补为 1 时，选择能支持判断的一个有效引用号。允许为 0 且已有依据足够时填 []。\n'
             + json.dumps(rows, ensure_ascii=False, separators=(',', ':')))
    patch_schema = {'type': 'object', 'properties': props, 'required': list(props), 'additionalProperties': False}
    formula_rows = correction.get('formulaRefsByIndex') or {}
    body = request.markdown if supplement else ''
    if len(formula_rows) < len(props):
        directory = reference_index(request, locations)
        body = directory if directory.startswith(body) else body + '\n' + directory
    if formula_rows:
        note += '\n各条目使用各自列出的构成依据。需要重新判断内容时填 reassess=true，由宿主恢复全文审查。'
    return body + note, repair_schema({**supplement, 'repairs': patch_schema}, allow_reassessment=bool(supplement or formula_rows))


def repair_schema(fields, *, allow_reassessment):
    schema = {'type': 'object', 'properties': dict(fields), 'additionalProperties': False}
    if allow_reassessment:
        schema['properties']['reassess'] = {'type': 'boolean'}
        schema['anyOf'] = [{'required': list(fields)}, {'required': ['reassess'], 'properties': {'reassess': {'const': True}}}]
    else:
        schema['required'] = list(fields)
    return schema


def corrected_verdict(response, request):
    correction = output_correction.get()
    if not correction or not ('indexes' in correction or 'missingObjectives' in correction):
        return response
    if response.get('reassess'):
        error = AnalysisError('REVIEW_COVERAGE_INVALID', '审查人要求依据冻结全文重新判断覆盖情况。')
        error.requires_full_review = True
        raise error
    verdict = deepcopy(correction['verdict'])
    if 'missingObjectives' in correction:
        for number in correction['missingObjectives']:
            verdict['coverage'].append({**response['objectives'][number], 'objective': int(number)})
        for issue in response['issues']:
            if issue not in verdict['issues']:
                verdict['issues'].append(issue)
    from .review_reference_index import numbered_locations
    locations = numbered_locations(request)
    for index in correction.get('indexes', []):
        refs = response['repairs'][str(index)]
        refs = [locations[ref - 1] if isinstance(ref, int) else ref for ref in refs]
        verdict['coverage'][index]['evidenceRefs'] = list(dict.fromkeys(retained_refs(correction, index) + refs))
    return verdict

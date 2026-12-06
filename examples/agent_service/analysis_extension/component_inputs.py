"""Freeze direct formula components from explicitly selected, compatible period receipts."""
from collections import defaultdict

from .actions import source_identity
from .adapters.budget_v2 import data_context, receipt_from_capture
from .grid_files import captured_cells
from .formulas import reference_candidates
from .models import AnalysisError, digest
from .prepared_inputs import prepared_forms


def select_components(captures, member_dimension, periods=None):
    if not isinstance(member_dimension, str) or not member_dimension or member_dimension == 'DATATIME':
        raise AnalysisError('COMPONENT_DIMENSION', '选择区分各分项的业务维度，时期由来源单元格确定。')
    requested = set(periods or [])
    if periods is not None and (not requested or len(requested) != len(periods)):
        raise AnalysisError('COMPONENT_PERIODS', '请列出需要的实际时期，每个时期只填一次。')
    cells_by_key = {}
    selections = []
    basis = None
    for capture in captures:
        ref = capture['captureRef']
        origin = [source_identity(capture), data_context(receipt_from_capture(capture)['context'])]
        forms = list(prepared_forms(capture))
        if len(forms) != 1:
            raise AnalysisError('COMPONENT_FORM', '每份回执需要一个已定位的表展开；有多份观察时用具体选区。', {'captureRef': ref})
        step, form, context, observation = forms[0]
        catalog = form['preparation']
        if not catalog.get('targetKeysComplete') or not catalog['targetKeys']:
            raise AnalysisError('COMPONENT_ROOTS', '来源未完整定位要求的公式目标。', {'captureRef': ref})
        all_cells = list(captured_cells(capture, form))
        by_key = {cell['key']: cell for cell in all_cells}
        by_address = defaultdict(list)
        for cell in all_cells:
            address = (cell.get('formulaStructure') or {}).get('address')
            if address:
                by_address[address].append(cell)
        accepted = []
        for root_key in catalog['targetKeys']:
            root = by_key.get(root_key, {})
            root_dims = {**context.get('effectiveDimensions', {}), **root.get('dimensions', {})}
            period = root_dims.get('DATATIME')
            if requested and period and period not in requested:
                continue
            structure = root.get('formulaStructure') or {}
            if not period or structure.get('status') != 'PARSED' or not structure.get('references'):
                raise AnalysisError('COMPONENT_STRUCTURE', '该时期目标没有可展开的直接公式分项。',
                                    {'captureRef': ref, 'cellKey': root_key, 'period': period})
            for address in dict.fromkeys(structure['references']):
                candidates = reference_candidates(structure, address, by_address, by_key)
                if len(candidates) != 1:
                    raise AnalysisError('COMPONENT_REFERENCE', '本观察中公式引用未唯一定位。', {'captureRef': ref, 'address': address})
                cell = candidates[0]
                dims = {**context.get('effectiveDimensions', {}), **cell.get('dimensions', {})}
                member = dims.get(member_dimension)
                if not member or dims.get('DATATIME') != period or root_dims.get(member_dimension) == member:
                    raise AnalysisError('COMPONENT_GRAIN', '直接引用未形成所选分项与同一时期的明细。', {'dimension': member_dimension, 'period': period})
                signature = digest([origin, context['target']['formBindingKey'],
                    root.get('modelCode'), root.get('measureCode'), {k:v for k,v in root_dims.items() if k != 'DATATIME'},
                    cell.get('modelCode'), cell.get('measureCode'), {k:v for k,v in dims.items() if k not in (member_dimension, 'DATATIME')},
                    cell.get('unit')])
                if basis is not None and basis != signature:
                    raise AnalysisError('COMPONENT_BASIS', '所选观察的表、指标、单位、固定维度或快照不同，请分开准备。')
                basis = signature
                position = member, period
                if 'rawValueJson' not in cell or cell.get('issue'):
                    raise AnalysisError('COMPONENT_UNREAD', '该分项的来源单元格未成功读取。', {'member': member, 'period': period})
                if position in cells_by_key:
                    if cells_by_key[position] != cell['rawValueJson']:
                        raise AnalysisError('COMPONENT_VALUE_CONFLICT', '同一分项和时期出现不同来源值。', {'member': member, 'period': period})
                    continue
                cells_by_key[position] = cell['rawValueJson']
                accepted.append(cell['key'])
        if accepted:
            selections.append({'captureRef': ref, 'stepId': step, 'observationId': observation['observationId'],
                               'cellKeys': accepted, 'grain': [member_dimension], 'role': 'PRIMARY'})
    members = sorted({m for m, _ in cells_by_key})
    expected = sorted(requested or {p for _, p in cells_by_key})
    missing = [(m, p) for m in members for p in expected if (m, p) not in cells_by_key]
    if not cells_by_key or missing:
        raise AnalysisError('COMPONENT_COVERAGE', '已取得的分项与时期没有覆盖所选范围。',
                            {'missingCount': len(missing), 'missingExamples': missing[:12], 'periods': expected})
    return selections, {'memberDimension': member_dimension, 'members': members, 'periods': expected,
                        'cellCount': len(cells_by_key)}

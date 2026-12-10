"""按已声明的交付引用组织核对材料；完整来源和产物仍由分析存储保留。"""
from copy import deepcopy


def _references(value, known):
    if isinstance(value, str):
        return {value} if value in known else set()
    children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return set().union(*(_references(child, known) for child in children)) if children else set()


def project_analysis_review(material):
    """保留主体概览和错误；只剔除无交付引用、无计算依赖的探索性表格。"""
    from .execution_evidence import project_execution_material
    material = project_execution_material(material)
    derived = {item['derivedId']: item for item in material.get('derived', [])}
    runs = {item['runRef']: item for item in material.get('pythonRuns', []) if item.get('runRef')}
    known = set(derived) | set(runs)
    roots = _references({key: material.get(key) for key in (
        'documentBindings', 'claims', 'completion', 'answerOutputRefs', 'reviewTargets')}, known)
    superseded = {ref for run in runs.values() if run.get('status') == 'COMPLETED'
                  for ref in run.get('supersedesRunRefs', []) if ref in runs}
    if not roots and not superseded:
        return material
    # Preserve the difference between a delivered result and execution context.
    # An old exploratory mistake is only blocking if it affects the selected
    # result. The reviewer still gets the full conservative dependency chain.
    if roots:
        material = {**material, 'reviewTargets': sorted(roots)}
    required = set(roots)
    required.update(ref for ref, item in derived.items() if item.get('pythonRunRef') in roots)
    # 正文可能直接提及标量；错误、空值及诊断也不能因未展示而隐藏。
    for reference, item in derived.items():
        if item.get('operator') == 'PYTHON' and item.get('pythonRunRef') in superseded:
            continue  # Explicit replacement; delivery roots/dependencies still win.
        if not roots or item.get('outputKind') != 'TABLE' or item.get('executionStatus') != 'COMPLETED' or item.get('diagnostics'):
            required.add(reference)
    required.update(ref for ref, run in runs.items() if ref not in superseded
                    and (not roots or run.get('status') not in (None, 'COMPLETED')))
    pending = list(required)
    while pending:
        reference = pending.pop()
        record = derived.get(reference, runs.get(reference, {}))
        # Snapshot inputs are retained for auditing. Only declared output/input
        # identities establish execution dependencies, not incidental IDs in
        # an unused table, old purpose text or a replacement change ledger.
        fields = ('inputRefs', 'sourceFactIds', 'pythonRunRef') if reference in derived else ('inputRefs',)
        dependencies = _references({key: record.get(key) for key in fields}, known)
        if reference in runs and record.get('status') == 'COMPLETED' and record.get('supersedesRunRefs'):
            # A correction can receive the former outputs in its frozen input set. Keep that
            # input and its producer available for code review. Only a declared output-level
            # dependency or a delivery reference makes the old output a result to review itself.
            replaced = set(record['supersedesRunRefs'])
            for row in record.get('inputRecords', []):
                prev = row.get('ref')
                producer = derived.get(prev, {}).get('pythonRunRef')
                if prev in dependencies and producer in replaced and producer in runs:
                    dependencies.remove(prev)
                    dependencies.add(producer)
        dependencies -= required
        required.update(dependencies)
        pending.extend(dependencies)
    kept_derived = [item for item in material.get('derived', []) if item['derivedId'] in required]
    kept_runs = [item for item in material.get('pythonRuns', []) if not item.get('runRef') or item['runRef'] in required]
    if len(kept_derived) == len(derived) and len(kept_runs) == len(material.get('pythonRuns', [])):
        return material
    result = deepcopy(material)
    result['derived'], result['pythonRuns'] = deepcopy(kept_derived), deepcopy(kept_runs)
    result['reviewProjection'] = {
        'basis': 'DELIVERY_REFERENCES_AND_TRANSITIVE_INPUTS',
        'retainedFactCount': len(material.get('facts', [])),
        'omittedExploratoryTableCount': sum(item.get('outputKind') == 'TABLE' and ref not in required
                                            for ref, item in derived.items()),
        'omittedDerivedCount': len(derived) - len(kept_derived),
        'omittedPythonRunCount': len(material.get('pythonRuns', [])) - len(kept_runs),
        'allSelectedFactsPreserved': True,
        'supersededRuns': [{'runRef': ref, 'supersededBy': [run['runRef'] for run in runs.values()
                           if ref in run.get('supersedesRunRefs', []) and run.get('status') == 'COMPLETED']}
                          for ref in superseded if ref not in required],
        'meaning': '已保留来源事实、原始执行输入及交付所依赖的计算。未选用的探索表格和已明确更正的旧结果保存在原始分析记录中。',
    }
    return result

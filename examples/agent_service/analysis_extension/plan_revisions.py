"""Revise an implementation using frozen inputs and actual replacement outputs."""
from copy import deepcopy

from .models import AnalysisError, digest
from .scalar_references import reference_id

# These express source verification or a conversion obligation, not a statistical method.
SOURCE_OPERATORS = {'FORMULA_CHECK', 'RECONCILE', 'CONVERT'}
RULE_OPERATORS = {'SUM', 'LINEAR'}


def effective_tasks(artifact):
    tasks = deepcopy(artifact.get('plan', {}).get('workPlan', []))
    updates = {item['taskId']: item for item in artifact.get('workRefs', [])}
    for task in tasks:
        update = updates.get(task['taskId'], {})
        for key in ('refs', 'operator', 'revisionReason'):
            if key in update:
                task[key] = deepcopy(update[key])
    return tasks


def delivery_calculation_status(artifact):
    """Validate the actual report bindings and required work, including upstream calculations."""
    derived = {value['derivedId']: value for value in artifact['derivedValues']}
    selected = set(artifact['freeDocument']['valueRefs'])
    selected.update(artifact['freeDocument'].get('answerOutputRefs', []))
    selected.update(reference_id(ref) for task in effective_tasks(artifact)
                    if task.get('kind') == 'COMPUTATION' for ref in task.get('refs', []))
    pending = list(selected)
    seen = set()
    while pending:
        ref = pending.pop()
        if ref in seen:
            continue
        value = derived.get(ref)
        if not value:
            if isinstance(ref, str) and ref.startswith('derived_'):
                return 'BLOCKED'
            continue
        if value.get('calculationValidation') != 'PASS':
            return 'BLOCKED'
        seen.add(ref)
        pending.extend(reference_id(r) for r in value.get('inputRefs', []))
    return 'PASS' if seen else 'NOT_APPLICABLE'


def _unbound_monthly_sum(base, task):
    """Recover a failed monthly subtotal by the source scenario named in its original work item."""
    from .native_analysis import _monthly_observations
    from .period_trends import observed_period
    facts = {row['factId']: row for row in base.get('facts', ())}
    candidates = {}
    scene_codes = set()
    shared_scope = None
    for value in base.get('derivedValues', ()):
        if value.get('operator') != 'SUM':
            continue
        rows = [facts.get(reference_id(ref)) for ref in value.get('inputRefs', ())]
        if (len(rows) < 2 or not all(rows) or not _monthly_observations(rows, {'DATATIME'})
                or not any(issue.get('code') == 'RULE_REQUIRED' for issue in value.get('diagnostics', ()))):
            return None
        source = rows[0]
        scene = (source.get('dimensionNames') or {}).get('MD_SCENE')
        scene_code = (source.get('dimensions') or {}).get('MD_SCENE')
        context = source.get('context') or source.get('dataContext') or {}
        if (not scene_code or scene_code in scene_codes or not scene or scene in candidates
                or not context.get('sourceId') or not context.get('snapshotId')):
            return None
        scope = (context.get('sourceId'), context.get('snapshotId'), source.get('formName'), source.get('taskName'),
                 source.get('metricKey'), source.get('sourceMeasureCode'), source.get('unit'), source.get('scale'),
                 tuple(sorted((d,v) for d,v in source['dimensions'].items() if d not in ('DATATIME','MD_SCENE'))),
                 tuple(sorted(observed_period(row) for row in rows)))
        if shared_scope is not None and shared_scope != scope:
            return None
        shared_scope = scope
        scene_codes.add(scene_code)
        candidates[scene] = value['derivedId']
    matches = [ref for scene, ref in candidates.items() if scene in task.get('title', '')]
    return matches[0] if len(candidates) > 1 and len(matches) == 1 else None


def _allocation_inputs(base, previous, incoming, known):
    """Recover quota targets and supporting history from a single verified monthly allocation."""
    if (previous.get('operator') != 'LINEAR' or incoming.get('operator') != 'PYTHON'
            or previous.get('requiredEvidence') or len(incoming.get('refs', ())) != 1
            or any(op.get('operator') == 'LINEAR' and (op.get('ruleRef') or op.get('comparabilityRef'))
                   for op in base.get('plan', {}).get('operations', ()))
            or len([t for t in effective_tasks(base) if t.get('kind') == 'COMPUTATION']) != 1):
        return None
    ref = incoming['refs'][0]
    value = known.get(ref, {}) if isinstance(ref, str) else {}
    proof = value.get('allocationEvidence') or {}
    if (value.get('calculationValidation') != 'PASS' or not proof.get('annualScopes')
            or not proof.get('columns') or value.get('operator') != 'PYTHON'):
        return None
    run = next((r for r in base.get('pythonRuns', ()) if r.get('runRef') == value.get('pythonRunRef')), {})
    quotas = set((run.get('allocation') or {}).get('annualRefs', ()))
    inputs = set(value.get('inputRefs', ()))
    available = {f['factId'] for f in base.get('facts', ())}
    if (len(quotas) != proof.get('annualMembers') or not quotas <= inputs or not quotas
            or not inputs <= available or (not previous.get('targetRefs') and inputs != available)):
        return None
    return quotas, inputs - quotas


def _allocation_amount_columns(table):
    columns = (table.get('allocationEvidence') or {}).get('columns') or {}
    if 'memberColumns' in columns:
        return set(columns['memberColumns'].values())
    if all(columns.get(key) for key in ('member', 'period', 'amount')):
        return {columns['amount']}
    return set()


def revision_basis(base, previous, incoming):
    """Use only the frozen execution, never a model-declared failure or success flag."""
    old, new = previous.get('operator'), incoming.get('operator', previous.get('operator'))
    if old == new or old not in SOURCE_OPERATORS | RULE_OPERATORS:
        return None

    def reject(message):
        raise AnalysisError('INVALID_WORK_PLAN', message, {
            'taskId': previous['taskId'], 'requiresSourceQuery': False,
            'hint': '保留业务目标、范围和规则。方法误选须填写 revisionReason，并绑定已成功执行且覆盖原目标的结果；来源公式、勾稽和单位换算要求不能降级。'})

    if (old in SOURCE_OPERATORS or previous.get('requiredEvidence') == 'FORMULAS') and new != 'PYTHON':
        reject('来源核对、构成分析或单位换算要求不能替换成普通统计。')
    reason = incoming.get('revisionReason')
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1024:
        reject('修正已声明的业务运算需要 revisionReason，说明方法误选及新方法如何回答原目标。')
    known = {value['derivedId']: value for value in base.get('derivedValues', [])}
    operations = {'derived_' + value['id']: value for value in base.get('plan', {}).get('operations', [])}
    refs = [reference_id(ref) for ref in previous.get('refs', [])]
    if (not refs and not previous.get('targetRefs') and old == 'SUM' and new == 'DESCRIBE'
            and incoming.get('refs') and all(isinstance(ref, dict) and ref.get('field') == 'sum' for ref in incoming['refs'])):
        source_ref = _unbound_monthly_sum(base, previous)
        if source_ref:
            refs = [source_ref]
    attempts = [known[ref] for ref in refs if ref in known and known[ref].get('operator') == old]
    # A planner may correct an operation before execution. Completion still
    # requires actual replacement outputs and exactly the original targets.
    if any(operations.get(ref, {}).get('ruleRef') or operations.get(ref, {}).get('comparabilityRef') for ref in refs) or any(value.get('ruleRef') or value.get('ruleSource') or value.get('comparabilityRef')
           or operations.get(value['derivedId'], {}).get('ruleRef')
           or operations.get(value['derivedId'], {}).get('comparabilityRef') for value in attempts):
        reject('计算已经绑定业务规则，须修复原规则下的运算，不能改用普通统计绕过。')
    facts = {fact['factId'] for fact in base.get('facts', [])}
    # Rule-based methods can consume derived inputs. Only actual, fully resolvable
    # input chains establish the original population; a prose label never does.
    pending = [ref for value in attempts for ref in value.get('inputRefs', [])]
    recovered_groups = []
    plan_tables = {}
    recovered_attempts = set()
    if old == 'SUM':
        from .engine import frozen_group_operands
        for value in attempts:
            # A selected result table is distinct from a group of source facts.
            # Its frozen selector still identifies the table when the selector
            # was sent to a source-only operator and produced no rows.
            selector = operations.get(value['derivedId'], {}).get('select', {})
            table_ref = selector.get('inputRef')
            if (new == 'PYTHON' and not value.get('inputRefs')
                    and any(d.get('code') == 'EMPTY_INPUT' for d in value.get('diagnostics', ()))
                    and isinstance(table_ref, str) and table_ref in known):
                table = known[table_ref]
                amount_columns = _allocation_amount_columns(table)
                if (set(selector) != {'inputRef', 'columnName'} or table.get('outputKind') != 'TABLE'
                        or table.get('calculationValidation') != 'PASS' or not table.get('pythonRunRef')
                        or selector.get('columnName') not in amount_columns):
                    reject('分月合计须能定位到已验证方案表的金额列。')
                plan_tables.setdefault(table_ref, set()).add(selector['columnName'])
                recovered_attempts.add(value['derivedId'])
            if not value.get('inputRefs') and any(d.get('code') == 'UNKNOWN_VALUE' for d in value.get('diagnostics', ())):
                groups = frozen_group_operands(operations.get(value['derivedId'], {}), base.get('scope', {}))
                if not groups:
                    reject('原计算引用未定位到已保存的输入组，无法核对替代计算的范围。')
                group_facts = {ref for group in groups for ref in group['factRefs']}
                recovered_groups.append(group_facts)
                pending.extend(group_facts)
    if plan_tables and any(not value.get('inputRefs') and value['derivedId'] not in recovered_attempts
                           for value in attempts):
        reject('部分原计算输入尚未定位，不能只核对已识别的一版方案。')
    for table_ref, selected in plan_tables.items():
        if selected != _allocation_amount_columns(known[table_ref]):
            reject('替代计算必须能核对原方案表中所选费用的范围。')
        pending.append(table_ref)
    if not attempts:
        pending.extend(ref for ref in refs if ref in facts)
        pending.extend(ref for key in refs for ref in operations.get(key, {}).get('inputRefs', []))
    targets, visited = set(previous.get('targetRefs', [])), set()
    while pending:
        ref = reference_id(pending.pop())
        if ref in visited:
            continue
        visited.add(ref)
        if ref in facts:
            targets.add(ref)
        elif ref in known and known[ref].get('inputRefs'):
            pending.extend(known[ref]['inputRefs'])
        else:
            reject('原计算输入尚不明确，不能证明替代方法覆盖同一业务范围。')
    supporting = set()
    allocation = _allocation_inputs(base, previous, incoming, known) if not attempts else None
    if allocation:
        quotas, history = allocation
        if not targets or targets == quotas:
            targets = quotas
            supporting = history
    if not targets:
        reject('原工作项没有绑定可核对的输入。先保留原算子，用 AnalysisBuild 将该工作项的 refs 关联到原运算 id，'
               '再用同范围的成功结果修订方法。')
    if old == 'SUM':
        from .engine import source_aggregation_rule
        by_ref = {fact['factId']: fact for fact in base.get('facts', [])}
        if any(source_aggregation_rule([by_ref[r] for r in refs]) for refs in [targets, *recovered_groups]):
            reject('来源已提供原生聚合规则，须保留该业务规则，不能以描述统计替代。')
    return {'taskId': previous['taskId'], 'title': previous['title'],
            'previousOperator': old, 'operator': new, 'previousRefs': deepcopy(previous.get('refs') or refs),
            'targetRefs': sorted(targets), 'reason': reason.strip(),
            **({'allocationTableRefs': sorted(plan_tables)} if plan_tables else {}),
            **({'supportingRefs': sorted(supporting)} if supporting else {}),
            'failureCodes': sorted({item['code'] for value in attempts for item in value['diagnostics'] if item.get('code')}),
            'baseAnalysisRef': base.get('analysisRef')}


def record_revisions(base, artifact):
    """Validate replacements after execution; all entry points commit atomically."""
    from .completion import computation_coverage
    previous = {task['taskId']: task for task in effective_tasks(base)}
    known = {item.get('factId', item.get('derivedId')): item
             for item in artifact['facts'] + artifact['derivedValues']}
    history = deepcopy(base.get('methodRevisions', []))
    for task in effective_tasks(artifact):
        old = previous.get(task['taskId'])
        if old is None:
            continue
        basis = revision_basis(base, old, task)
        if basis is None:
            continue
        covered = set()
        for ref in task.get('refs', []):
            value = known.get(reference_id(ref), {})
            if 'derivedId' not in value:
                continue
            ready, matches, targets, _ = computation_coverage(value, known, task.get('operator'), ref)
            if ready and matches:
                covered.update(targets)
        expected = set(basis['targetRefs']) | set(basis.get('supportingRefs', ()))
        if basis.get('allocationTableRefs'):
            # Two plans can depend on identical annual amounts yet allocate
            # them differently. The replacement must have read both tables.
            pending = [reference_id(ref) for ref in task.get('refs', ())]
            visited, table_refs = set(), set()
            while pending:
                ref = pending.pop()
                if ref in visited:
                    continue
                visited.add(ref)
                value = known.get(ref, {})
                if value.get('allocationEvidence'):
                    table_refs.add(ref)
                else:
                    pending.extend(reference_id(r) for r in value.get('inputRefs', ()))
            if table_refs != set(basis['allocationTableRefs']):
                raise AnalysisError('INVALID_WORK_PLAN', '替代计算须使用原工作项选中的全部分月方案表。', {
                    'taskId': task['taskId'], 'expectedTables': basis['allocationTableRefs'],
                    'usedTables': sorted(table_refs), 'requiresSourceQuery': False})
        if covered != expected:
            raise AnalysisError('INVALID_WORK_PLAN', '替代方法须已成功执行，并精确覆盖原计算目标；不能缩小范围或混入对照。', {
                'taskId': task['taskId'], 'missingTargetRefs': sorted(expected - covered),
                'unexpectedTargetRefs': sorted(covered - expected), 'requiresSourceQuery': False})
        basis['refs'] = deepcopy(task['refs'])
        basis['revisionId'] = digest(basis)
        if not any(item['revisionId'] == basis['revisionId'] for item in history):
            history.append(basis)
    if history:
        artifact['methodRevisions'] = history
    return history


def prune_replaced_failures(artifact):
    """Remove only inactive failed attempts, leaving referenced failures blocking."""
    revisions = artifact.get('methodRevisions', [])
    if not revisions:
        return
    known = {value['derivedId']: value for value in artifact['derivedValues']}
    operations = {'derived_' + op['id']: op for op in artifact['plan'].get('operations', [])}
    def dependencies(ref):
        return {reference_id(item) for item in known.get(ref, {}).get('inputRefs', [])} | {
            (reference_id(item) if reference_id(item) in known else 'derived_' + reference_id(item))
            for item in operations.get(ref, {}).get('inputRefs', [])}
    candidates = {reference_id(ref) for item in revisions for ref in item['previousRefs']}
    while True:
        more = {ref for ref, value in known.items() if value.get('calculationValidation') != 'PASS'
                and dependencies(ref) & candidates}
        if more <= candidates:
            break
        candidates.update(more)
    active, pending = set(), [reference_id(ref) for task in effective_tasks(artifact) for ref in task.get('refs', [])]
    pending += [ref for ref, value in known.items() if value.get('calculationValidation') == 'PASS']
    while pending:
        ref = pending.pop()
        if ref in active:
            continue
        active.add(ref)
        pending.extend(dependencies(ref) - active)
    removed = {ref for ref in candidates - active if ref in known and known[ref].get('calculationValidation') != 'PASS'}
    if removed:
        artifact['derivedValues'] = [value for value in artifact['derivedValues'] if value['derivedId'] not in removed]
        artifact['plan']['operations'] = [op for op in artifact['plan'].get('operations', []) if 'derived_' + op['id'] not in removed]
        artifact['planDigest'] = digest(artifact['plan'])
        artifact['calculationValidation'] = ('BLOCKED' if any(value.get('calculationValidation') != 'PASS'
                                                            for value in artifact['derivedValues']) else 'PASS')

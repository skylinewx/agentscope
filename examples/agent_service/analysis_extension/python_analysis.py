"""Execute secondary analysis against immutable facts, then register derived values."""
import asyncio
from copy import deepcopy
import json
import logging
import sys
from time import perf_counter, time
from uuid import uuid4

from .models import AnalysisError, canonical, digest, now
from .grid_contract import GRID_WHERE_FIELDS
from .numeric_policy import NUMERIC_POLICY
from .execution_evidence import delivery_projection
from .execution_recovery import remove_archived_journal
from .execution_resources import PYTHON_DEFAULT_TIMEOUT_SECONDS, PYTHON_MAX_TIMEOUT_SECONDS
from .python_products import bind_single_grid, load_files, products, deliver_files


def input_with_receipt(record, source):
    """Join the stored source of this exact input without changing its calculation identity."""
    keys = ('pythonRunRef', 'captureRef', 'captureRefs', 'sourceContextId', 'taskName', 'formName', 'cellKey')
    return {**deepcopy(record), **{key: deepcopy(source[key]) for key in keys if key in source}}


def input_record(ref, value, facts=None):
    """执行与复用使用同一输入投影，补核验引用不应使未改变的数据重新计算。"""
    record = {'ref': ref, **{key: deepcopy(value[key]) for key in
        ('value', 'valueState', 'unit', 'scale', 'period', 'executionPeriod', 'dimensions', 'dimensionNames',
         'effectiveDimensions', 'objectId', 'objectLabel', 'headers', 'measureCode', 'sourceMeasureCode',
         'formula', 'formulaStatus', 'cellAddress', 'inputRole', 'inputMemberships', 'grain', 'rowIdentity',
         'stepId', 'bindingRef', 'observationId', 'batchId', 'rowIndex', 'columnName', 'cellKey',
         'operator', 'checkScope', 'sourceValue', 'localValue', 'localDifference', 'difference', 'formulaTrace',
         'outputKind', 'columns', 'rows', 'data', 'text', 'filename', 'sourceFactIds', 'kind', 'contentDigest') if key in value}}
    # New business fields survive without maintaining a closed schema. Only
    # host evidence/validation bookkeeping is excluded from executable inputs.
    host_fields = {'factId', 'derivedId', 'scopeId', 'captureRef', 'captureRefs', 'sourceOrigins',
                   'sourceContextId', 'receiptVerification', 'verificationRecords', 'verificationStatus',
                   'calculationValidation', 'sourceConsistency', 'diagnostics', 'pythonRunRef',
                   'inputRefs', 'reviewInputRefs', 'objectLabelState', 'objectLabelCaptureRefs', 'recordKey', 'recordTable'}
    host_fields.add('expression')  # Source-address syntax stays in immutable evidence.
    record.update({key: deepcopy(item) for key, item in value.items() if key not in record and key not in host_fields})
    from .business_records import record_identity
    identity = record_identity(value)
    if identity: record['recordTable'] = identity['table']
    if value.get('operator') and value['operator'] != 'PYTHON':
        # COUNT、SORT、公式等算子结构不同，完整保留其业务输出，避免脚本再查一次派生详情。
        record.update({key: deepcopy(item) for key, item in value.items()
                       if key not in ('derivedId', 'scopeId', 'inputRefs', 'sourceFactIds')})
    if value.get('operator') == 'FORMULA_CHECK':
        # 与页面绑定使用同一字段解释，不能将逐层缺数改成本层缺数，或把差额重算为另一口径。
        from .validation import executable_field, selected_value
        for field in ('sourceValue', 'localValue', 'localDifference', 'difference'):
            record[field] = selected_value(value, field) if executable_field(value, field) else None
    if value.get('operator') in ('SORT', 'RANK') and facts is not None and value.get('calculationValidation') == 'PASS':
        from .document_data import compile_datasets
        datasets, _ = compile_datasets({'facts': facts, 'derivedValues': [value]}, [{'key': 'input', 'valueRef': ref}])
        record.update(datasets['input'])
    from .business_dataset import project
    return project(record)


def file_continuation(grid_inputs, file_inputs):
    """文件执行只返回执行引用；后续代码复用已授权输入，不伪造业务分析版本。"""
    inputs = {key: deepcopy(value) for key, value in (('gridInputs', grid_inputs), ('fileInputs', file_inputs)) if value}
    return {'input': inputs,
            'hint': '这是文件执行记录，未创建 analysisRef。若还需计算，沿用 input 中的文件引用并提交新代码和 requestKey；不要把 pythonRunRef 填入 analysisRef。'}


async def execute_python(code, inputs, timeout_seconds, *, execution_context=None):
    from .execution_runner import execute
    try:
        return await execute(code, inputs, timeout_seconds, execution_context)
    except AnalysisError as error:
        from .input_contract import field_catalog
        error.details = {**(error.details or {}), 'inputCatalog': field_catalog(inputs, examples=0),
                         'requiresSourceQuery': False}
        if error.details.get('type') == 'NameError':
            error.details.update(nextAction='FIX_CODE_NAME', inputVariable='inputs', outputVariable='result',
                hint='宿主提供 inputs、grid_rows、D/Decimal；其他名称由代码定义。修正代码后复用冻结输入，不重新取数。')
        elif error.details.get('type') == 'InvalidOperation':
            error.details.update(nextAction='CHECK_DECIMAL_INPUT',
                hint='先按实际 measureCode 或 cellKeys 选择业务格再转换 value；保留空值和异常原值，不把读取失败当 0。')
        elif error.details.get('type') == 'InputRequestError' or 'grid_rows 筛选字段' in error.details.get('message', ''):
            error.details.update(nextAction='FIX_GRID_FILTER', availableWhereFields=sorted(GRID_WHERE_FIELDS))
        raise


def validate_python_work_plan(work_plan, operations, base=None):
    """在构建或执行前指出脚本产物与原生算子混用，避免生成报告后才发现待办无法完成。"""
    from .completion import validate_source_task_fields
    known = {value['derivedId'] for value in (base or {}).get('derivedValues', [])}
    known.update(reference for operation in operations
                 if isinstance(operation, dict) and isinstance(operation.get('id'), str)
                 for reference in (operation['id'], 'derived_' + operation['id']))
    for task in work_plan or []:
        if not isinstance(task, dict):
            continue
        validate_source_task_fields(task)
        if task.get('kind') != 'COMPUTATION' or task.get('operator') in (None, 'PYTHON'):
            continue
        if not isinstance(task.get('refs', []), list):
            continue
        unknown = [reference for reference in task.get('refs', []) if isinstance(reference, str) and reference not in known]
        if unknown:
            raise AnalysisError('PYTHON_WORK_PLAN_OPERATOR',
                '工作项引用本次脚本输出时，operator 使用 PYTHON；原生算子工作项应引用 operations 的实际结果。',
                {'taskId': task.get('taskId'), 'operator': task['operator'], 'unresolvedRefs': unknown,
                 'path': '/workPlan', 'requiresSourceQuery': False,
                 'hint': '脚本自行计算比例或合计时使用 kind=COMPUTATION、operator=PYTHON，refs 填 result.name；FORMULA_CHECK/RECONCILE 等原生检查继续保留原算子并在 operations 中声明，不能用脚本替代来源公式检查。'})


async def analyze(service, code=None, purpose=None, requestKey=None, analysisRef=None, inputRefs=None, timeoutSeconds=PYTHON_DEFAULT_TIMEOUT_SECONDS,
                  captureRefs=None, selections=None, scope=None, fileInputs=None, gridInputs=None, workPlan=None,
                  answerOutputs=None, operations=None, fallbackReason=None, supersedesRunRefs=None, retryOfRunRef=None,
                  inputSetRef=None, dimensionFilter=None, filterInputRef=None, registerRunRef=None, allocation=None, monthlyPlan=None,
                  _recover_missing_history=True):
    await service.authorize()
    if registerRunRef is not None:
        if any(arg is not None for arg in (code, purpose, fallbackReason, analysisRef, inputRefs, captureRefs,
                                           selections, scope, fileInputs, gridInputs, operations, retryOfRunRef,
                                           supersedesRunRefs, inputSetRef, dimensionFilter, filterInputRef, allocation, monthlyPlan)):
            raise AnalysisError('PYTHON_REGISTRATION', '登记已完成运行只提交 registerRunRef、requestKey、workPlan 和需要的 answerOutputs。')
        execution = service.store.get_python_run(service.owner, registerRunRef)
        if execution.get('status') != 'COMPLETED' or not execution.get('registrationError') or not execution.get('sourceAnalysisRef'):
            raise AnalysisError('PYTHON_REGISTRATION', '只有执行成功且工作项登记失败的运行可重新登记。')
        if not isinstance(requestKey, str) or not requestKey or not isinstance(workPlan, list) or not workPlan:
            raise AnalysisError('PYTHON_REGISTRATION', '请提供本次登记的 requestKey 和修正后的工作项。')
        base = service.store.get_analysis(service.owner, execution['sourceAnalysisRef'])
        validate_python_work_plan(workPlan, [], base)
        expected = {t['taskId']: t for t in execution.get('registrationPlan', []) if isinstance(t, dict) and isinstance(t.get('taskId'), str)}
        if any(not isinstance(t, dict) or not isinstance(t.get('taskId'), str) for t in workPlan):
            raise AnalysisError('INVALID_WORK_PLAN', '每个工作项需要 taskId。')
        actual = {t['taskId']: t for t in workPlan}
        from .completion import formula_correction
        from .plan_revisions import effective_tasks
        committed = {t['taskId']: t for t in effective_tasks(base)}
        for task_id, previous in expected.items():
            prior = committed.get(task_id)
            if prior and prior['kind'] != previous.get('kind') and formula_correction(base, prior, previous) is None:
                # Older runs could execute before a conflicting edit to a source task was rejected.
                # continue_plan carries the committed task forward and validates any explicit revision.
                continue
            updated = actual.get(task_id, {})
            # Historical runs may have an inadmissible calculation method on a source task.
            # Its business identity still applies. Only genuine computation tasks own methods and targetRefs.
            if (not updated or any(previous.get(k) != updated.get(k) for k in ('kind', 'objectiveRef', 'requiredEvidence'))
                    or previous.get('kind') == 'COMPUTATION' and (previous.get('operator') != updated.get('operator')
                        or not set(previous.get('targetRefs', [])) <= set(updated.get('targetRefs', [])))):
                raise AnalysisError('PYTHON_REGISTRATION', '仅修正结果绑定时须保留原工作项和目标。', {'taskId': task_id})
        seed = {'registerRunRef': registerRunRef, 'workPlan': workPlan, 'answerOutputs': answerOutputs}
        return register_outputs(service, base, execution, workPlan, answerOutputs, seed, 'register-python:' + requestKey)
    from .execution_policy import require
    require(service.turn, 'computations', 'AnalysisPython')
    prepared = None
    if filterInputRef is not None and dimensionFilter is None:
        raise AnalysisError('INPUT_SET_SELECTION', '筛选某个已采用的输入组时，同时提供 dimensionFilter。')
    if dimensionFilter is not None and not inputSetRef:
        raise AnalysisError('INPUT_SET_SELECTION', '维度筛选适用于本次已冻结的 inputSetRef。')
    if inputSetRef is not None:
        if any(value is not None for value in (analysisRef, inputRefs, captureRefs, selections, scope,
                                               fileInputs, gridInputs, retryOfRunRef)):
            raise AnalysisError('INPUT_SET_SELECTION', 'inputSetRef 使用已冻结的完整输入，不与其他输入选择或失败重试混用。')
        from .prepared_inputs import task_basis
        prepared = service.store.get_input_set(service.owner, inputSetRef)
        if prepared['taskBasis'] != task_basis(service):
            raise AnalysisError('STALE_INPUT_SET', '用户条件或采用用途已变化，请按当前条件重新准备输入；原集合仍保留。')
        analysisRef = prepared['analysisRef']
        inputRefs = [item['ref'] for item in prepared['records']]
        if dimensionFilter is not None:
            if prepared['files'] or not analysisRef or not dimensionFilter:
                raise AnalysisError('INPUT_SET_SELECTION', '维度筛选需要有结构化事实的输入集，文件使用其网格读取条件。')
            from .member_filters import select_facts
            artifact = service.store.get_analysis(service.owner, analysisRef)
            usable = set(inputRefs)
            facts = [f for f in artifact['facts'] if f['factId'] in usable]
            inputs = {m['inputRef']: m.get('inputRole') for f in facts for m in f.get('inputMemberships', [])}
            if filterInputRef is not None:
                if filterInputRef not in inputs:
                    raise AnalysisError('INPUT_GROUP_REQUIRED', '所选输入组不在当前冻结结果中。', {'inputRefs': inputs})
                facts = [f for f in facts if any(m['inputRef'] == filterInputRef for m in f.get('inputMemberships', []))]
            elif len(set(inputs.values())) > 1:
                raise AnalysisError('INPUT_GROUP_REQUIRED', '已采用多个不同用途的输入组，按维度筛选时用 filterInputRef 指定用途。',
                                    {'inputRefs': inputs, 'requiresSourceQuery': False})
            selected = select_facts(facts, dimensionFilter, artifact['scope'].get('sourceScopes', []))
            inputRefs = [f['factId'] for f in selected]
            if not inputRefs:
                raise AnalysisError('EMPTY_INPUT', '已确认的维值组合没有匹配行。', {'requiresSourceQuery': False})
        gridInputs = [{'captureRef': item['captureRef'], 'fileRef': item['ref']}
                      for item in prepared['files'] if item.get('kind') == 'GRID_FILE'] or None
    from .code_decisions import decision, log_decision
    if monthlyPlan is not None and (code is not None or allocation is not None):
        raise AnalysisError('ALLOCATION_EVIDENCE', 'monthlyPlan 根据选定分项与历史生成计划，定制脚本使用 code 和 allocation。')
    capability_decision = decision(fallbackReason, purpose, code) if monthlyPlan is None else None
    if type(timeoutSeconds) is not int or not 1 <= timeoutSeconds <= PYTHON_MAX_TIMEOUT_SECONDS:
        raise AnalysisError('PYTHON_TIMEOUT_LIMIT', f'执行时间限定为 1—{PYTHON_MAX_TIMEOUT_SECONDS} 秒。')
    retry = None
    if retryOfRunRef is not None:
        if (not isinstance(retryOfRunRef, str) or any(value is not None for value in
                (analysisRef, inputRefs, captureRefs, selections, scope, fileInputs, gridInputs)) or operations):
            raise AnalysisError('PYTHON_RETRY_INPUT', 'retryOfRunRef 使用原冻结输入，不与新的输入选择或 operations 混用。')
        retry = service.store.get_python_run(service.owner, retryOfRunRef)
        if retry.get('status') == 'COMPLETED':
            if retry.get('registrationError'):
                raise AnalysisError('PYTHON_REGISTRATION', '这次脚本已执行成功。用 registerRunRef 修正工作项登记即可。',
                                    {'pythonRunRef': retryOfRunRef, 'executionStatus': 'COMPLETED',
                                     'requiresSourceQuery': False, 'recovery': {'tool': 'AnalysisPython', 'registerRunRef': retryOfRunRef}})
            raise AnalysisError('PYTHON_RETRY_INPUT', '这次 Python 已完成。用 AnalysisInspect 查看已存结果，再用 AnalysisTask(action=select_results) 选取答复产物。',
                                {'pythonRunRef': retryOfRunRef, 'executionStatus': 'COMPLETED', 'requiresSourceQuery': False,
                                 'nextRead': {'section': 'python', 'pythonRunRef': retryOfRunRef,
                                              'pythonPath': '/outputs', 'fields': ['derivedId']}})
        if retry.get('status') not in ('FAILED', 'CANCELLED') or not isinstance(retry.get('inputRecords'), list):
            raise AnalysisError('PYTHON_RETRY_INPUT', '仅可重试本会话保存了完整输入的失败或取消运行。')
        analysisRef = retry.get('sourceAnalysisRef')
        inputSetRef = retry.get('inputSetRef')
        dimensionFilter = retry.get('dimensionFilter')
        filterInputRef = retry.get('filterInputRef')
        if allocation is None and monthlyPlan is None:
            allocation = deepcopy(retry.get('allocation'))
        if inputSetRef:
            from .prepared_inputs import task_basis
            prepared = service.store.get_input_set(service.owner, inputSetRef)
            if prepared['taskBasis'] != task_basis(service):
                raise AnalysisError('STALE_INPUT_SET', '当前条件已变化，不能将旧冻结输入重试为本轮结果。')
        inputRefs = [item['ref'] for item in retry['inputRecords']]
        gridInputs = [{'captureRef': item['captureRef'], 'fileRef': item['ref']}
                      for item in retry.get('fileInputs', []) if item.get('kind') == 'GRID_FILE'] or None
    if isinstance(analysisRef, str) and analysisRef.startswith('python_'):
        raise AnalysisError('PYTHON_INPUT_REFS', 'pythonRunRef 是执行记录，不能作为 analysisRef。',
                            {'requiresSourceQuery': False, 'field': 'analysisRef',
                             'nextAction': 'CORRECT_REFERENCE_KIND',
                             'hint': '仅文件执行不会创建 analysisRef；继续同一文件时省略 analysisRef，沿用原 gridInputs/fileInputs。已有业务分析时使用工具实际返回的 analysisRef，不自行转换引用。'})
    if analysisRef and any(value is not None for value in (captureRefs, selections, scope)):
        raise AnalysisError('PYTHON_INPUT_REFS', 'analysisRef 与查询输入 captureRefs/selections/scope 二选一。')
    if workPlan is not None and (not isinstance(workPlan, list) or not analysisRef and captureRefs is None):
        raise AnalysisError('INVALID_WORK_PLAN', 'workPlan 随已有分析或查询输入登记；文件单独执行不创建业务分析计划。')
    if operations is not None and (not isinstance(operations, list) or len(operations) > service.store.limits.max_operations
                                   or operations and not analysisRef and captureRefs is None):
        raise AnalysisError('INVALID_OPERATIONS', 'operations 需要已选查询输入或 analysisRef，沿用现有算子容量。')
    operations = [] if operations is None else operations
    if workPlan:
        validate_python_work_plan(workPlan, operations, service.store.get_analysis(service.owner, analysisRef) if analysisRef else None)
    operation_ids = {'derived_' + operation['id'] for operation in operations
                     if isinstance(operation, dict) and isinstance(operation.get('id'), str)}
    if captureRefs is not None:
        if not scope:
            raise AnalysisError('PYTHON_INPUT_REFS', '直接处理已准备查询结果时提供 captureRefs 和 scope。',
                                {'missingFields': ['scope'],
                                 'requiresSourceQuery': False})
        # 计算尚未执行时先登记必要工作，输出名称在执行成功后绑定真实派生引用。
        pending_work = deepcopy(workPlan)
        for task in pending_work or []:
            if (isinstance(task, dict) and task.get('kind') == 'COMPUTATION'
                    and task.get('operator') in (None, 'PYTHON')):
                task['refs'] = []
        built = await service.build(captureRefs, selections, scope, operations, 'python-input:' + requestKey,
                                    workPlan=pending_work)
        analysisRef = built['analysisRef']
    elif analysisRef and operations:
        pending_work = deepcopy(workPlan)
        # A method replacement is committed only after the Python result exists.
        # Native prerequisites may run first without replacing the failed task.
        previous_tasks = {task['taskId']: task for task in service.store.get_analysis(service.owner, analysisRef)['plan'].get('workPlan', [])}
        pending_work = [task for task in pending_work or [] if not
                        (isinstance(task, dict) and task.get('operator') == 'PYTHON' and task.get('taskId') in previous_tasks
                         and previous_tasks[task['taskId']].get('operator') != 'PYTHON')]
        for task in pending_work or []:
            if isinstance(task, dict) and task.get('kind') == 'COMPUTATION' and task.get('operator') in (None, 'PYTHON'):
                task['refs'] = []
        built = await service.build(operations=operations, requestKey='python-input:' + requestKey,
                                    baseAnalysisRef=analysisRef, workPlan=pending_work)
        analysisRef = built['analysisRef']
    base = service.store.get_analysis(service.owner, analysisRef) if analysisRef else None
    from .input_state import snapshot, require_unchanged, validate_analysis
    input_state = snapshot(service)
    if base is not None:
        from .protocol import validate_artifact
        validate_artifact(base)
        validate_analysis(service, base)
        if workPlan:
            from .completion import continue_plan
            continue_plan(base, base['plan']['scope'], workPlan)
    if service.turn is not None and base is not None:
        from .grouping_policy import grouping_issues
        issues = grouping_issues(service.turn, base)
        if issues:
            raise AnalysisError('GROUPING_RESULT_REQUIRED', issues[0]['message'], {'issues': issues})
    known = {item.get('factId', item.get('derivedId')): item for item in base['facts'] + base['derivedValues']} if base else {}
    from .prepared_inputs import usable_input

    excluded_operations = []
    if inputRefs is None:
        inputRefs = [fact['factId'] for fact in base['facts']] if base else []
        if base:
            # 同一调用里的构成核对可能因来源空值未完成，不应阻断独立的统计。
            # 保留原核对结果和工作项状态，只将可用于计算的派生值自动送入 Python。
            for value in base['derivedValues']:
                if value['derivedId'] not in operation_ids:
                    continue
                if usable_input(value):
                    inputRefs.append(value['derivedId'])
                else:
                    excluded_operations.append({'ref': value['derivedId'],
                        'executionStatus': value.get('executionStatus'), 'valueState': value.get('valueState')})
    elif operations and isinstance(inputRefs, list):
        inputRefs = ['derived_' + reference if isinstance(reference, str) and 'derived_' + reference in operation_ids else reference
                     for reference in inputRefs]
        if prepared:
            inputRefs = list(dict.fromkeys(inputRefs + [ref for ref in operation_ids if ref in known and usable_input(known[ref])]))
            excluded_operations = [{'ref': ref, 'valueState': known[ref].get('valueState')}
                                   for ref in operation_ids if ref in known and not usable_input(known[ref])]
    max_refs = service.store.limits.max_facts + service.store.limits.max_operations if prepared else 5000
    if (not isinstance(inputRefs, list) or len(inputRefs) > max_refs
            or any(not isinstance(ref, str) for ref in inputRefs) or len(set(inputRefs)) != len(inputRefs)
            or any(ref not in known for ref in inputRefs)):
        raise AnalysisError('PYTHON_INPUT_REFS', f'冻结输入必须是当前分析内不重复的真实事实或派生值；当前资源上限为 {max_refs} 项。')
    inputs = []
    for ref in inputRefs:
        value = known[ref]
        if not usable_input(value):
            raise AnalysisError('PYTHON_INPUT_UNVERIFIED', '所选输入不能用于计算；保留其诊断，改用本次计算实际需要的可用输入。',
                                {'ref': ref, 'analysisRef': analysisRef, 'requiresSourceQuery': False,
                                 'valueState': value.get('valueState'),
                                 'calculationValidation': value.get('calculationValidation'),
                                 'nextRead': {'section': 'derived' if 'derivedId' in value else 'facts',
                                              'analysisRef': analysisRef}})
        inputs.append(input_record(ref, value, base['facts'] if base else None))
    if retry is not None:
        extras = retry.get('inputRecordExtras', {})
        inputs = [{key: value for key, value in deepcopy(item).items() if key not in extras.get(item['ref'], [])}
                  for item in retry['inputRecords']]
        files = deepcopy([item for item in retry.get('fileInputs', []) if item.get('kind') != 'GRID_FILE'])
    elif prepared is not None:
        files = deepcopy([item for item in prepared['files'] if item.get('kind') != 'GRID_FILE'])
    else:
        files = load_files(service, [] if fileInputs is None else fileInputs)
    from .grid_files import resolve_input
    if gridInputs is not None and (not isinstance(gridInputs, list) or not 1 <= len(gridInputs) <= 20):
        raise AnalysisError('GRID_INPUT_LIMIT', 'gridInputs 指定 1—20 个已捕获的网格文件。')
    grids = [resolve_input(service, specification) for specification in gridInputs or []]
    if retry is not None or prepared is not None:
        frozen_files = retry.get('fileInputs', []) if retry is not None else prepared['files']
        frozen = {item['ref']: item for item in frozen_files if item.get('kind') == 'GRID_FILE'}
        if any(frozen[item['ref']]['sha256'] != item['sha256'] for item in grids):
            raise AnalysisError('PYTHON_RETRY_INPUT_CHANGED', '原冻结网格摘要发生变化，不能用新来源替换后重试。')
        grids = [{**deepcopy(frozen[item['ref']]), '_path': item['_path']} for item in grids]
    if service.turn is not None:
        for value in grids:
            service.turn._add_query_capture(value['captureRef'])
    if len({value['ref'] for value in grids}) != len(grids):
        raise AnalysisError('GRID_INPUT_LIMIT', '同一网格文件不能重复指定。')
    files.extend(grids)
    known.update({value['ref']: value for value in files})
    inputs.extend(files)
    inputRefs = inputRefs + [value['ref'] for value in files]
    if not inputs:
        raise AnalysisError('PYTHON_INPUT_REFS', '需要分析事实、查询回执或工作区数据文件作为输入。')
    superseded_runs = []
    if supersedesRunRefs is not None:
        previous_runs = {run['runRef']: run for run in (base or {}).get('pythonRuns', [])}
        if retry is not None:
            # The explicitly selected failed attempt has already passed owner,
            # frozen-input and task-basis validation. It need not have produced
            # a successful artifact to be named by its own corrective retry.
            previous_runs[retryOfRunRef] = retry
        if prepared and isinstance(supersedesRunRefs, list):
            # InputSet keeps its original base immutable. An explicitly named
            # later run belongs to the same input set even though it is absent
            # from that original artifact. Never substitute the latest run.
            for ref in supersedesRunRefs:
                if not isinstance(ref, str) or ref in previous_runs:
                    continue
                try:
                    prior = service.store.get_python_run(service.owner, ref)
                except AnalysisError:
                    continue
                if prior.get('inputSetRef') == inputSetRef and prior.get('status') == 'COMPLETED':
                    previous_runs[ref] = prior
        if (not isinstance(supersedesRunRefs, list) or len(supersedesRunRefs) > 20
                or any(not isinstance(ref, str) or ref not in previous_runs
                       for ref in supersedesRunRefs)):
            raise AnalysisError('INVALID_SUPERSEDED_RUN', '替代声明须明确引用本分析或同一冻结输入集中的旧执行；不能跨分析替换。')
        superseded_runs = [previous_runs[ref] for ref in dict.fromkeys(supersedesRunRefs)]
    state = service.turn.state if service.turn else {}
    from .allocation_evidence import allocation_operand_window
    window = allocation_operand_window(state, monthlyPlan or allocation, inputs, state.get('allocationHistory'))
    if window and base and (allocation is not None or monthlyPlan is not None):
        from .allocation_material import component_quota_window
        from .empty_sources import allocation_empty_reads
        window = component_quota_window(base, window, state.get('queryIntent'))
        empty = allocation_empty_reads(service, base)
        if empty:
            window = {**window, 'emptyHistoryReads': empty}
    if window and (monthlyPlan is not None or allocation is not None):
        from .allocation_evidence import requested_allocation_places
        # A selected plan can already carry an explicit precision from the user's earlier turn.
        # Without a confirmed precision, the quota's preparation metadata supplies the default.
        if window.get('requestedPlaces') is None:
            window = {**window, 'requestedPlaces': requested_allocation_places(state.get('request', ''))}
    if not window and (monthlyPlan is not None or allocation is not None):
        raise AnalysisError('ALLOCATION_PERIOD', '先在本轮 AnalysisTask 声明用户给定的历史期间 historyPeriod，再核对月度计划。')
    from .monthly_plan import annual_period, bind_plan_coordinates
    if window is not None and (monthlyPlan is not None or allocation is not None):
        from .allocation_calendar import annual_request, confirm_legacy_window, read_calendar
        if 'calendarReceipts' not in window:
            window = await confirm_legacy_window(service, service.turn, window, state.get('allocationCalendar'))
        plan = monthlyPlan or allocation
        selected_refs = set(plan.get('annualRefs') or ())
        annual_codes = {r['dimensions']['DATATIME'] for r in inputs if r.get('ref') in selected_refs and (r.get('dimensions') or {}).get('DATATIME')}
        if code_period := annual_period(plan.get('annualPeriod'), inputs):
            annual_codes.add(code_period)
        requests = [annual_request(p[:4]) for p in sorted(annual_codes) if p[4:5] == 'N']
        calendar = await read_calendar(service, service.turn, requests, window['calendarReceipts'])
        window = {**window, 'calendarReceipts': calendar}
    if monthlyPlan is not None:
        from .monthly_plan import compile_plan
        spec = bind_plan_coordinates(monthlyPlan, inputs, base)
        try:
            allocation, code = compile_plan(spec, window, inputs)
        except AnalysisError as error:
            missing_quotas = (error.details or {}).get('requiredInput') == 'ANNUAL_QUOTAS'
            if (not missing_quotas and window.get('requestedMembers') and error.code in ('UNKNOWN_FILTER_MEMBER', 'ALLOCATION_EVIDENCE')):
                from .allocation_evidence import annual_member_names, missing_quota_members
                from .monthly_plan import annual_period
                period = annual_period(spec.get('annualPeriod'), inputs)
                annual_rows = [r for r in inputs if (r.get('dimensions') or {}).get('DATATIME') == period
                               and (r.get('dimensions') or {}).get('MD_SCENE') == spec.get('annualScenario')
                               and r.get('valueState') == 'PRESENT']
                missing_quotas = bool(missing_quota_members(window, annual_member_names(annual_rows, spec['memberDimension'])))
            if missing_quotas and base:
                from .allocation_material import annual_component_request, revision_quota_inputs
                from .query_contract import model_arguments
                recovered = await revision_quota_inputs(service, spec, window)
                if recovered:
                    raise AnalysisError('ALLOCATION_INPUTS_AVAILABLE', '上一版已核实各分项的年度额度。请采用这些额度和本轮读取的历史金额，再按选定规则编制。',
                                        {**recovered, 'requiresSourceQuery': False, 'nextTool': 'AnalysisTask',
                                         'declare': {'mode':'ANALYSIS','goal':state.get('goal') or state['request'],
                                                     'subjectSources':recovered['subjectSources']}}) from error
                if retry := annual_component_request(base, window, state.get('queryIntent')):
                    raise AnalysisError('ALLOCATION_EVIDENCE', '当前输入缺少所需分项的年度额度，可直接按原表、机构和年度查询。',
                                        {**(error.details or {}), 'requiredInput': 'ANNUAL_QUOTAS', 'budgetQuery': model_arguments(retry)}) from error
            if _recover_missing_history and error.code == 'ALLOCATION_EVIDENCE' and (error.details or {}).get('missingPeriods'):
                from .allocation_material import recover_history
                observed = [input_with_receipt(row, known[row['ref']]) for row in inputs]
                recovered = await recover_history(service, spec, window, observed)
                if recovered:
                    if window.get('requiredMethod') == 'HISTORY_SHARE' and not workPlan and not supersedesRunRefs:
                        from .allocation_material import calculate_observed_plan
                        result = await calculate_observed_plan(service, recovered, spec)
                        result['allocationCorrection'] = {'method': 'HISTORY_SHARE', 'actualCount': recovered['actualCount'],
                                                          'inputReason': '补齐所选分项各自的历史回执'}
                        return result
                    raise AnalysisError('ALLOCATION_INPUTS_AVAILABLE', '原输入缺少历史月份。已按分项的业务坐标取得本轮实际。请明确采用这组来源后重算。',
                        {**recovered, 'requiresSourceQuery': False, 'nextTool': 'AnalysisTask',
                         'declare': {'mode':'ANALYSIS','goal':state.get('goal') or state['request'],
                                     'subjectSources': recovered['subjectSources']},
                         'next': '采用上述完整 subjectSources。随后按本次 monthlyPlan 在新输入上计算，原冻结输入仍可独立复核。'}) from error
            raise
        capability_decision = decision('按已选历史及固定规则逐项分配年度额度', purpose, code)
    elif allocation is not None:
        allocation = bind_plan_coordinates(allocation, inputs, base)
    if allocation and not allocation.get('baseline'):
        from .allocation_evidence import referenced_history_plan
        previous = referenced_history_plan(service, allocation, inputs)
        if previous:
            allocation = {**allocation, 'baseline': previous}
    from .execution_environment import image_fingerprint
    request = {'numericPolicyVersion': NUMERIC_POLICY, 'runtimeVersion': image_fingerprint(),
               'python': {'analysisRef': analysisRef, 'inputRefs': inputRefs, 'code': code,
                         'purpose': purpose, 'timeoutSeconds': timeoutSeconds}, 'inputDigest': digest(inputs)}
    registration_context = (retry or {}).get('registrationContext')
    if registration_context is None and base and service.turn is not None and service.turn.state.get('request'):
        from .completion_issues import calculation_context
        current = calculation_context(service.turn, base)
        if (any(base.get(field) != value for field, value in current.items())
                or ('objectiveCoverage' in base and 'objectiveCoverage' not in current)):
            registration_context = current
    if registration_context:
        request['python']['computationContextDigest'] = digest(registration_context)
    if allocation is not None:
        request['python']['allocation'] = {'basis': deepcopy(allocation), 'window': window}
    if retryOfRunRef:
        request['python']['retryOfRunRef'] = retryOfRunRef
    if inputSetRef:
        request['python']['inputSetRef'] = inputSetRef
    if dimensionFilter is not None:
        request['python']['dimensionFilter'] = deepcopy(dimensionFilter)
    if filterInputRef is not None:
        request['python']['filterInputRef'] = filterInputRef
    request['python']['capabilityDecision'] = capability_decision
    if supersedesRunRefs: request['python']['supersedesRunRefs'] = list(dict.fromkeys(supersedesRunRefs))
    if workPlan is not None:
        from .work_bindings import python_bindings
        request['python']['workPlan'] = deepcopy(python_bindings(workPlan, answerOutputs))
    key = 'python:' + requestKey
    if base is None:
        reused_run = service.store.find_request(service.owner, 'python', key, digest(request))
        if reused_run:
            from .service import compact_derived
            execution = service.store.get_python_run(service.owner, reused_run)
            from .query_result_evidence import bind_answer_outputs
            return {'pythonRunRef': reused_run, 'status': 'COMPLETED', 'derivedValues': compact_derived(execution['outputs']),
                    **({'inputSetRef': inputSetRef} if inputSetRef else {}),
                    **bind_answer_outputs(service, execution, answerOutputs),
                    'continuation': {'input': {'inputSetRef': inputSetRef}} if inputSetRef else file_continuation(gridInputs, fileInputs),
                    **delivery_projection(execution)}
    reused = service.store.find_request(service.owner, 'build', key, digest(request)) if base else None
    if reused:
        artifact = service.store.get_analysis(service.owner, reused)
        from .query_result_evidence import bind_answer_outputs
        execution = artifact['pythonRuns'][-1]
        service._record_completed_build(artifact['analysisRef'])
        return {**service._built(artifact), 'pythonRunRef': execution['runRef'],
                'excludedOperationInputs': execution.get('excludedOperationInputs', []),
                **bind_answer_outputs(service, execution, answerOutputs, analysis_ref=artifact['analysisRef'])}
    started = perf_counter()
    # 每次实际执行有独立记录；同参数的新请求或失败重试不能覆盖旧执行证据。
    run_ref = 'python_' + uuid4().hex
    from .execution_policy import record
    record(service.turn, 'PYTHON_EXECUTION', run_ref, status='STARTED')
    from .execution_resources import ExecutionPolicy
    policy = ExecutionPolicy.configured()
    saved_files = [{key: value for key, value in item.items() if key != '_path'} for item in files]
    execution = {'runRef': run_ref, 'code': code, 'purpose': purpose, 'inputRefs': inputRefs,
                 'inputSetRef': inputSetRef,
                 **({'registrationContext': deepcopy(registration_context)} if registration_context else {}),
                 **({'dimensionFilter': deepcopy(dimensionFilter)} if dimensionFilter is not None else {}),
                 **({'filterInputRef': filterInputRef} if filterInputRef is not None else {}),
                 'supersedesRunRefs': list(dict.fromkeys(supersedesRunRefs or [])),
                 **({'allocation': deepcopy(allocation)} if allocation is not None else {}),
                 'capabilityDecision': capability_decision,
                 'excludedOperationInputs': excluded_operations,
                 'inputDigest': digest(inputs), 'startedAt': now(), 'timeoutSeconds': timeoutSeconds,
                 'sourceAnalysisRef': analysisRef, 'parentAttemptRef': retryOfRunRef,
                 'fileInputs': saved_files, 'precisionPolicy': NUMERIC_POLICY, 'numericPolicyVersion': NUMERIC_POLICY,
                 'nullPolicy': 'EXPLICIT_IN_CODE',
                 'executionDeadline': time() + policy.queue_seconds + 2 * policy.prepare_seconds
                    + timeoutSeconds + 3 * policy.cleanup_seconds + 60,
                 # 来源凭据单独冻结，不参与计算输入摘要；补充同值来源不会使旧计算失效。
                 'inputRecords': [input_with_receipt(value, known[value['ref']]) for value in inputs
                                  if value['ref'] not in {item['ref'] for item in files}],
                 'businessValidation': 'NOT_REVIEWED', 'runtime': 'ISOLATED_PYTHON'}
    from .computation_replacement import replacement_changes
    execution['replacementChanges'] = [replacement_changes(prior, execution) for prior in superseded_runs]
    by_ref = {value['ref']: value for value in inputs}
    execution['inputRecordExtras'] = {item['ref']: sorted(set(item) - set(by_ref[item['ref']]))
                                      for item in execution['inputRecords']}
    # 先保存执行请求。取消、超时、代码错误仍有独立记录，不伪造成功分析版本。
    service.store.save_python_run(service.owner, run_ref, {**execution, 'status': 'RUNNING'})
    try:
        outputs = await execute_python(code, inputs, timeoutSeconds, execution_context={
            'runRef': run_ref, 'sessionKey': service.owner.key,
            'journalRoot': service.store.root / 'python-input-journals' / digest(service.owner.key)})
        execution.update(getattr(outputs, 'runtime_metadata', {}))
        execution['inputDeliveryManifest'] = outputs.input_delivery_manifest
        execution['inputDeliverySummary'] = outputs.input_delivery_summary
        positions = bind_single_grid(outputs, inputs, execution['inputDeliveryManifest'])
        if positions:
            execution['singleGridSourceBinding'] = {'ref': inputs[0]['ref'], 'outputIndices': positions}
        values = products(outputs, known, inputRefs, base['scope']['scopeId'] if base else run_ref, run_ref)
        if allocation is not None:
            from .allocation_evidence import verify_allocation
            proof = verify_allocation(allocation, window, inputs, values)
            for value in values:
                if value['derivedId'] == 'derived_' + run_ref + '_' + allocation['output']:
                    if previous := allocation.get('baseline'):
                        from .allocation_evidence import compare_allocation
                        prior = service.store.get_analysis(service.owner, previous['analysisRef'])
                        proof['comparison'] = compare_allocation(proof, value, prior, previous['outputRef'])
                    value['allocationEvidence'] = proof
        for value in values:
            value['reviewInputRefs'] = list(inputRefs)
        deliver_files(service, values)
        execution.update(status='COMPLETED', outputs=values, elapsedMs=round((perf_counter()-started)*1000, 2))
        record(service.turn, 'PYTHON_EXECUTION', run_ref, status='COMPLETED')
        service.store.save_python_run(service.owner, run_ref, execution)
        remove_archived_journal(service.store, service.owner, run_ref)
        logging.getLogger(__name__).info('代码分析 执行=%s 环境=%s 输入=%d 产物=%d 准备毫秒=%.2f 执行毫秒=%.2f 总耗时毫秒=%.2f',
                                        run_ref, execution['runtime'], len(inputs), len(values),
                                        execution.get('prepareMs', 0), execution.get('executeMs', 0), execution['elapsedMs'])
    except BaseException as error:
        record(service.turn, 'PYTHON_EXECUTION', run_ref, status='FAILED', errorCode=getattr(error, 'code', type(error).__name__))
        evidence = getattr(error, 'execution_evidence', {})
        execution.update(evidence.get('runtime', {}))
        if evidence.get('inputDeliveryManifest') is not None:
            execution['inputDeliveryManifest'] = evidence['inputDeliveryManifest']
        execution.update(status='CANCELLED' if isinstance(error, asyncio.CancelledError) else 'FAILED',
                         error=error.as_dict() if isinstance(error, AnalysisError) else {'type': type(error).__name__},
                         elapsedMs=round((perf_counter()-started)*1000, 2))
        service.store.save_python_run(service.owner, run_ref, execution)
        if execution.get('inputDeliveryManifest'):
            # Failed/cancelled attempts keep partial evidence in the run too.
            # The WAL is redundant only after that durable write succeeds.
            remove_archived_journal(service.store, service.owner, run_ref)
        if isinstance(error, AnalysisError):
            error.details = {**(error.details or {}), 'pythonRunRef': run_ref,
                             'nextRead': {'section': 'python', 'pythonRunRef': run_ref}}
            if not error.details.setdefault('requiresSourceQuery', False):
                error.details['retryInput'] = {'retryOfRunRef': run_ref}
            if error.code == 'ALLOCATION_EVIDENCE' and not error.details['requiresSourceQuery'] and allocation and monthlyPlan is None:
                from .monthly_plan import history_retry_plan
                plan = history_retry_plan(allocation, window, inputs)
                if plan:
                    error.details['recovery'] = {'tool': 'AnalysisPython', 'retryOfRunRef': run_ref,
                                                 'requestKey': 'monthly-plan-' + run_ref, 'purpose': purpose,
                                                 'monthlyPlan': plan, 'answerOutputs': ['monthly_plan']}
            if analysisRef:
                error.details['analysisRef'] = analysisRef
        raise
    finally:
        log_decision(execution)
        from .timing import record_timing
        record_timing(getattr(service, 'turn', None), 'pythonExecution',
                      (perf_counter() - started) * 1000, includedIn='calculation',
                      pythonRunRef=run_ref, status=execution['status'], inputCount=len(inputs),
                      outputCount=len(execution.get('outputs', [])), codeChars=len(code),
                      prepareMs=execution.get('prepareMs'), executeMs=execution.get('executeMs'),
                      inputDeliveryCount=len(execution.get('inputDeliveryManifest', {}).get('reads', [])))
    if base is None:
        service.store.complete_python_request(service.owner, key, digest(request), run_ref)
        from .service import compact_derived
        from .query_result_evidence import bind_answer_outputs
        return {'pythonRunRef': run_ref, 'status': 'COMPLETED', 'derivedValues': compact_derived(values),
                **({'inputSetRef': inputSetRef} if inputSetRef else {}),
                **bind_answer_outputs(service, execution, answerOutputs),
                'continuation': {'input': {'inputSetRef': inputSetRef}} if inputSetRef else file_continuation(gridInputs, fileInputs),
                **delivery_projection(execution),
                'boundary': ('网格来源及冻结文件已绑定；inputDeliverySummary 记录宿主实际提供范围，不证明算法使用正确。公式和业务聚合仍沿用预算口径。'
                             if grids else '工作区文件已冻结并执行；文件内容不是预算来源核验证据。')}
    require_unchanged(service, input_state)
    return register_outputs(service, base, execution, workPlan, answerOutputs, request, key)


def register_outputs(service, base, saved, workPlan, answerOutputs, request, key):
    from .input_state import validate_analysis
    from .query_result_evidence import bind_answer_outputs
    validate_analysis(service, base)
    execution = dict(saved)
    execution.pop('registrationError', None)
    execution.pop('registrationPlan', None)
    run_ref = execution['runRef']
    analysisRef = base['analysisRef']
    reused = service.store.find_request(service.owner, 'build', key, digest(request))
    if reused:
        registered = service.store.get_analysis(service.owner, reused)
        service._record_completed_build(reused)
        return {**service._built(registered), 'pythonRunRef': run_ref,
                **bind_answer_outputs(service, execution, answerOutputs, analysis_ref=reused)}
    values = execution['outputs']
    grids = [v for v in execution.get('fileInputs', []) if v.get('kind') == 'GRID_FILE']
    artifact = deepcopy(base)
    if context := execution.get('registrationContext'):
        artifact.pop('objectiveCoverage', None)
        artifact.update(deepcopy(context))
    artifact['captureRefs'] = list(dict.fromkeys([*artifact['captureRefs'], *[value['captureRef'] for value in grids]]))
    artifact['derivedValues'] += values
    existing_runs = {run['runRef']: run for run in artifact.get('pythonRuns', [])}
    for ref in execution.get('supersedesRunRefs', []):
        if ref not in existing_runs:
            existing_runs[ref] = service.store.get_python_run(service.owner, ref)
    artifact['pythonRuns'] = [{k: v for k, v in run.items() if k != 'registrationContext'}
                              for run in [*existing_runs.values(), execution]]
    artifact.update(claims=[], viewPlan=[], findings=[], actions=[], baseAnalysisRef=analysisRef)
    for field in ('freeDocument', 'delivery'):
        artifact.pop(field, None)
    artifact['calculationValidation'] = 'PASS' if all(value['calculationValidation'] == 'PASS' for value in artifact['derivedValues']) else 'BLOCKED'
    artifact['planDigest'] = digest([base['planDigest'], request])
    try:
        # 执行与登记分别留痕：计划引用不合法不能把已执行的脚本伪装成执行失败。
        if workPlan is not None:
            from .completion import continue_plan, completion_summary, validate_target_continuity
            output_refs = {value['derivedId'].removeprefix('derived_' + run_ref + '_'): value['derivedId'] for value in values}
            from .work_bindings import python_bindings
            assignments = python_bindings(workPlan, answerOutputs) if (
                isinstance(answerOutputs, list) and all(isinstance(n, str) and n in output_refs for n in answerOutputs)) else workPlan
            _, effective_work = continue_plan(base, base['plan']['scope'], assignments)
            known = {v.get('factId', v.get('derivedId')) for v in base['facts'] + base['derivedValues']}
            output_refs.update({ref.removeprefix('derived_'): ref for ref in known if ref.startswith('derived_')})
            for task in effective_work:
                if task.get('kind') == 'COMPUTATION':
                    from .scalar_references import normalize_reference
                    aliases = {**output_refs, **{ref: ref for ref in known}}
                    task['refs'] = [normalize_reference(ref, aliases) for ref in task.get('refs', [])]
            artifact['plan']['workPlan'] = effective_work
            artifact.pop('workRefs', None)
            completion_summary(artifact)
            validate_target_continuity(base, artifact)
            from .plan_revisions import record_revisions, prune_replaced_failures
            record_revisions(base, artifact)
            prune_replaced_failures(artifact)
        artifact = service.store.build(service.owner, request, artifact, key, analysisRef)
    except AnalysisError as error:
        execution['registrationError'] = error.as_dict()
        execution['registrationPlan'] = deepcopy(saved.get('registrationPlan', workPlan or []))
        service.store.save_python_run(service.owner, run_ref, execution)
        error.details = {**(error.details or {}), 'pythonRunRef': run_ref, 'executionStatus': 'COMPLETED',
                         'registrationStatus': 'FAILED', 'requiresSourceQuery': False,
                         'recovery': {'tool': 'AnalysisPython', 'registerRunRef': run_ref,
                                      'hint': '脚本已执行成功。仅修正 workPlan 与输出归属，使用新 requestKey 登记，不再执行脚本。'},
                         'nextRead': {'section': 'python', 'pythonRunRef': run_ref}}
        raise
    service._record_completed_build(artifact['analysisRef'])
    return {**service._built(artifact), 'pythonRunRef': run_ref,
            'excludedOperationInputs': execution.get('excludedOperationInputs', []),
            **bind_answer_outputs(service, execution, answerOutputs, analysis_ref=artifact['analysisRef']),
            'boundary': '代码已执行且输出引用有效；业务含义仍须核对，原始来源事实未改变。'}

"""Bounded exact operators; business rules and sum expectations are explicit."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, ROUND_HALF_UP, localcontext
import re

from .models import AnalysisError, decimal_text, decimal_value, digest, precise_sum

OPERATORS = {"SORT", "RANK", "COUNT", "SUM", "DIFFERENCE", "RATIO", "LINEAR", "CONVERT", "FORMULA_CHECK", "RECONCILE", "ARITHMETIC", "DESCRIBE"}


class RuleRegistry:
    def __init__(self, rules: dict | None = None):
        self.rules = rules or {}
        for key, rule in self.rules.items():
            if not rule.get("version") or not rule.get("source") or not rule.get("operators") or not set(rule["operators"]) <= OPERATORS:
                raise AnalysisError("INVALID_RULE", "登记规则需要来源、版本及明确算子范围。")
            if 'comparability' in rule:
                from .comparability import validate_policy
                validate_policy(rule['comparability'])
        self.version = digest(self.rules)

    def resolve(self, ref, operator, facts):
        rule = self.rules.get(ref)
        if not rule or operator not in rule["operators"]:
            raise AnalysisError("RULE_REQUIRED", "该业务计算需要有来源且适用的已登记规则。")
        for field, expected in rule.get("appliesTo", {}).items():
            if any(_field(fact, field) != expected for fact in facts):
                raise AnalysisError("RULE_NOT_APPLICABLE", "已登记规则不适用于所选指标或范围。")
        return rule


def _field(value, field):
    for part in field.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def frozen_group_operands(operation, scope):
    """Resolve collection operands by the complete set of frozen group identities."""
    refs = operation.get('inputRefs')
    if (operation.get('operator') not in ('SUM', 'DESCRIBE')
            or not isinstance(refs, list) or not refs or not all(isinstance(ref, str) for ref in refs)
            or len(refs) != len(set(refs))):
        return []
    if 'select' in operation:
        selector = operation['select']
        if selector != {'inputRefs': refs} and not (len(refs) == 1 and selector == {'inputRef': refs[0]}):
            return []
    groups = [g for g in scope.get('inputGroups', ()) if g.get('inputRef') in refs and g.get('factRefs')]
    return groups if len(groups) == len(refs) and {g['inputRef'] for g in groups} == set(refs) else []


def _select(facts, operation, known, source_scopes=()):
    if operation.get("inputRefs"):
        try:
            return [known[ref] for ref in operation["inputRefs"]]
        except KeyError as exc:
            missing = [ref for ref in operation['inputRefs'] if ref not in known]
            raise AnalysisError("UNKNOWN_VALUE", "计算引用不存在或尚未计算的值。",
                                {'missingRefs': missing, 'nextAction': 'USE_EXISTING_VALUE_REFS',
                                 'hint': '使用真实 factId、derivedId 或前序运算 id；不要重新查询已有数据。'}) from exc
    # Supplemental formula observations explain an adopted population. They are
    # not extra population rows. Explicit factRefs still address every dependency.
    selected = [fact for fact in facts if operation.get('operator') == 'FORMULA_CHECK'
                or not fact.get('inputMemberships')
                or any(item.get('inputPurpose', 'VALUES') == 'VALUES' for item in fact['inputMemberships'])]
    selector = operation.get("select", {})
    allowed = {"cellKey", "measureCode", "objectId", "bindingRef", "period", "sourceContextId", "dimensions",
               "batchId", "columnName", "inputRole", "sourceObjectId", "inputRef", "inputRefs"}
    if set(selector) - allowed:
        raise AnalysisError("INVALID_SELECTOR", "计算选择器包含不支持的字段。")
    group_refs = ([selector['inputRef']] if 'inputRef' in selector else selector.get('inputRefs'))
    if group_refs is not None:
        if (not isinstance(group_refs, list) or not group_refs or any(not isinstance(ref, str) for ref in group_refs)
                or len(group_refs) != len(set(group_refs))):
            raise AnalysisError('INVALID_SELECTOR', '输入组选择使用 inputRef 或不重复的 inputRefs。')
        grouped = []
        for fact in selected:
            matches = [item for item in fact.get('inputMemberships', []) if item['inputRef'] in group_refs
                       and (operation.get('operator') == 'FORMULA_CHECK' or item.get('inputPurpose', 'VALUES') == 'VALUES')
                       and ('inputRole' not in selector or item['inputRole'] == selector['inputRole'])]
            if matches:
                if len({digest([item['grain'], item['rowIdentity']]) for item in matches}) != 1:
                    raise AnalysisError('INPUT_GRAIN_CONFLICT', '同一事实在不同粒度下不能隐式合并统计。')
                grouped.append({**fact, **{key: value for key, value in matches[0].items() if key != 'inputRef'}})
        selected = grouped
    for key, expected in selector.items():
        if key in ('inputRef', 'inputRefs', 'dimensions'):
            continue
        if key == 'inputRole' and group_refs is None:
            role_selected = []
            for fact in selected:
                memberships = [item for item in fact.get('inputMemberships', []) if item['inputRole'] == expected
                               and (operation.get('operator') == 'FORMULA_CHECK' or item.get('inputPurpose', 'VALUES') == 'VALUES')]
                if memberships:
                    if len({digest([item['grain'], item['rowIdentity']]) for item in memberships}) != 1:
                        raise AnalysisError('INPUT_GRAIN_CONFLICT', '相同用途包含不同粒度，需明确 inputRef。')
                    role_selected.append({**fact, **{name: value for name, value in memberships[0].items() if name != 'inputRef'}})
                elif fact.get(key) == expected:
                    role_selected.append(fact)
            selected = role_selected
        else:
            selected = [f for f in selected if f.get(key) == expected]
    if 'dimensions' in selector:
        from .member_filters import select_facts
        return select_facts(selected, selector['dimensions'], source_scopes)
    return selected


def _numeric(items, allow_display=False):
    if not items:
        raise AnalysisError("EMPTY_INPUT", "没有符合条件的数值。")
    if any(x.get("valueState") != "PRESENT" or x.get("calculationValidation", "PASS") != "PASS" for x in items):
        raise AnalysisError("INCOMPLETE_VALUES", "计算包含缺值、失败、冲突或尚未查询的项。")
    if not allow_display and any(x.get("precision") == "display_only" for x in items):
        raise AnalysisError("PRECISION_UNPROVEN", "显示精度不能直接作为精确计算输入。")
    return [decimal_value(x["value"]) for x in items]


def _comparable(facts, scope, same_metric=True, varying_dimensions=(), policy=None):
    from .comparability import check
    return check(facts, scope, same_metric, varying_dimensions, policy)


def monthly_aggregation_rule(facts):
    if not facts:
        return None
    periods, coordinates, sources, metrics = set(), set(), set(), set()
    for fact in facts:
        dims = fact.get('dimensions') or {}
        period = dims.get('DATATIME')
        proof = fact.get('periodAggregation') or {}
        measure = fact.get('sourceMeasureCode') or fact.get('measureCode')
        if (not isinstance(period, str) or not re.fullmatch(r'[0-9]{4}Y00(?:0[1-9]|1[0-2])', period)
                or period in periods or fact.get('period') != period or proof.get('method') != 'SUM'
                or not proof.get('ruleSource') or not fact.get('bindingRef') or not measure
                or not fact.get('dataContext') or fact.get('valueType') != 'DECIMAL_STRING'):
            return None
        periods.add(period)
        sources.add(proof['ruleSource'])
        coordinates.add(digest([fact['bindingRef'], measure, fact['dataContext'], period[:4],
                                {key: value for key, value in dims.items() if key != 'DATATIME'}]))
        metrics.add((fact['bindingRef'], fact.get('measureCode'), fact.get('cellKey')))
    if len(coordinates) != 1:
        return None
    policy = {'periods': sorted(periods)}
    if all(all(metric) for metric in metrics):
        policy['metrics'] = [dict(zip(('bindingRef', 'measureCode', 'cellKey'), metric)) for metric in sorted(metrics)]
    return {'version': digest(sorted(sources)), 'source': 'form_calendar:' + ','.join(sorted(sources)),
            'additive': True, 'exclusiveMembers': True, 'varyingDimensions': ['DATATIME'],
            'periods': sorted(periods), 'comparability': policy}


def source_aggregation_rule(facts):
    """Use period additivity from the form or member additivity from the native aggregate."""
    calendar = monthly_aggregation_rule(facts)
    if calendar is not None:
        return calendar
    if not facts or any(fact.get('calcType') != 'SUM'
                        or any(not fact.get(key) for key in ('batchId', 'tableDigest', 'columnName')) for fact in facts):
        return None
    if len({(fact['batchId'], fact.get('tableDigest'), fact.get('columnName')) for fact in facts}) != 1:
        return None
    aggregation = facts[0].get('aggregation') or {}
    grouping = aggregation.get('groupBy') or []
    if not grouping or any(fact.get('aggregation') != aggregation for fact in facts):
        return None
    dimensions = [item['dimCode'] + ('__' + item['field'] if item.get('field') else '') for item in grouping]
    if any(any(key not in fact.get('dimensions', {}) for key in dimensions) for fact in facts):
        return None
    if len({digest([fact['dimensions'][key] for key in dimensions]) for fact in facts}) != len(facts):
        return None
    return {'version': facts[0].get('tableDigest'), 'source': 'native_aggregation:' + facts[0]['batchId'],
            'additive': True, 'exclusiveMembers': True, 'varyingDimensions': dimensions}


def calculate(facts: list[dict], scope: dict, operations: list[dict], registry: RuleRegistry, relations=None, failure_cache=None) -> list[dict]:
    from .operation_contracts import validate_operation
    from .scalar_references import normalize_reference, reference_id, reference_key, scalar_record
    known = {f["factId"]: f for f in facts}
    results, names = [], set()
    input_basis = digest([facts, scope, registry.version]) if failure_cache is not None else None
    preceding_fingerprints = []
    for operation in operations:
        if not isinstance(operation, dict):
            raise AnalysisError('INVALID_OPERATION_ARGUMENT', '每项运算必须是对象。')
        oid, operator = operation.get("id", ""), operation.get("operator")
        if not isinstance(oid, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", oid) or oid in names:
            raise AnalysisError("INVALID_OPERATION_ID", "计算标识必须唯一且符合命名范围。")
        names.add(oid)
        operands = frozen_group_operands(operation, scope)
        if operands and not any(group['inputRef'] in known for group in operands):
            operation = dict(operation)
            refs = operation.pop('inputRefs')
            operation['select'] = {'inputRef': refs[0]} if len(refs) == 1 else {'inputRefs': refs}
        result = {"derivedId": "derived_" + oid, "operator": operator, "scopeId": scope["scopeId"],
                  "inputRefs": [], "ruleRef": operation.get("ruleRef"), "value": None,
                  "calculationValidation": "BLOCKED", "rounding": None, "diagnostics": []}
        failure_key = digest([input_basis, operation, preceding_fingerprints]) if failure_cache is not None else None
        try:
            if failure_cache is not None and failure_key in failure_cache:
                previous = failure_cache[failure_key]
                raise AnalysisError(previous['code'], previous['message'],
                                    {**previous.get('details', {}), 'repeatedRequest': True,
                                     'hint': '同一冻结输入与参数已失败；复用具体诊断，修正本项，不重查来源。'})
            validate_operation(operation)
            if operator not in OPERATORS:
                raise AnalysisError("UNSUPPORTED_OPERATOR", "不支持该计算类型。")
            # Comparators are available for explicit operations, never silently
            # included in the subject population's default selection.
            pool = facts
            selector = operation.get('select', {})
            explicit_input = selector.get('inputRole') or selector.get('batchId') or selector.get('inputRef') or selector.get('inputRefs')
            reference_only_member = (selector.get('objectId') in scope.get('referenceMembers', [])
                                     and selector.get('objectId') not in scope.get('members', []))
            if scope.get('referenceMembers') and not explicit_input and not reference_only_member:
                # An overlapping member in a reference population must not enter
                # primary totals twice. Legacy inputs have no per-fact role.
                pool = [f for f in facts if f.get('inputRole') == 'PRIMARY'
                        or 'inputRole' not in f and f['objectId'] in scope['members']]
            # 同一计算计划可直接引用前序运算 id；保存结果统一为真实 derivedId。
            aliases = {ref.removeprefix('derived_'): ref for ref in known if ref.startswith('derived_')}
            aliases.update({ref: ref for ref in known})
            bindings = [normalize_reference(ref, aliases) for ref in operation.get('inputRefs', [])]
            resolved = {**operation, 'inputRefs': [reference_id(ref) for ref in bindings]}
            items = _select(pool, resolved, known, scope.get('sourceScopes', []))
            if not bindings and not selector.get('inputRef') and not selector.get('inputRefs'):
                groups = {membership['inputRef'] for item in items for membership in item.get('inputMemberships', [])
                          if membership['inputRole'] == selector.get('inputRole', 'PRIMARY')}
                if len(groups) > 1:
                    raise AnalysisError('INPUT_GROUP_REQUIRED', '存在多个输入组，请用 select.inputRef 分别计算；明确跨组时用 select.inputRefs。',
                                        {'inputRefs': sorted(groups), 'requiresSourceQuery': False})
            if operator == 'ARITHMETIC':
                items = [scalar_record(item, binding, known) for item, binding in zip(items, bindings)]
                result['inputBindings'] = bindings
                result['selectedCoverageRefs'] = sorted({ref for item in items for ref in item['selectedCoverageRefs']})
            result["inputRefs"] = list(dict.fromkeys(x.get("factId", x.get("derivedId")) for x in items))
            if bindings and len({reference_key(ref) for ref in bindings}) != len(bindings):
                raise AnalysisError("DUPLICATE_INPUT", "同一事实不能在一个计算中重复计入。")
            source_ids = sorted({ref for item in items for ref in item.get("sourceFactIds", [item.get("factId")]) if ref})
            source_facts = [known[ref] for ref in source_ids]
            result["sourceFactIds"] = source_ids
            comparison_policy = None
            if operation.get('comparabilityRef'):
                if operator not in {'RANK', 'SUM', 'DIFFERENCE', 'RATIO', 'LINEAR', 'CONVERT'}:
                    raise AnalysisError('INVALID_COMPARABILITY_OPERATOR', '该算子不使用业务可比规则。')
                comparison_rule = registry.resolve(operation['comparabilityRef'], operator, source_facts)
                comparison_policy = comparison_rule.get('comparability')
                if not comparison_policy:
                    raise AnalysisError('RULE_REQUIRED', '所引用规则未声明可比范围。')
                result.update(comparabilityRef=operation['comparabilityRef'],
                              comparabilityVersion=comparison_rule['version'], comparabilitySource=comparison_rule['source'])
            chosen_groups = set(selector.get('inputRefs', [])) | ({selector['inputRef']} if selector.get('inputRef') else set())
            groups = [group for group in scope.get('inputGroups', []) if group['inputRef'] in chosen_groups]
            expected_members = ({member for group in groups for member in group['members']}
                                if chosen_groups else set(scope.get('members', [])))
            group_population = bool(chosen_groups) and {group['inputRef'] for group in groups} == chosen_groups and all(
                group['complete'] and group['populationComplete'] for group in groups)
            own_population = next((proof for proof in scope.get('populationEvidence', [])
                                   if proof.get('complete') and source_ids
                                   and set(source_ids) <= set(proof.get('factRefs', []))
                                   and set(proof.get('members', [])) == expected_members), None)
            if operation.get("wholePopulation") and scope["coverage"] != "COMPLETE" and not own_population and not group_population:
                raise AnalysisError("POPULATION_INCOMPLETE", "来源尚未证明该分析覆盖全部对象。")
            if operation.get('wholePopulation') and {f['objectId'] for f in items if 'objectId' in f} != expected_members:
                raise AnalysisError('POPULATION_MISMATCH', 'wholePopulation 的输入必须恰好覆盖主体 members，不能包含比较对象或遗漏主体。')
            result["scopeMeaning"] = "whole_population" if operation.get("wholePopulation") else "selected_members"
            if operation.get('wholePopulation') and own_population:
                result['populationEvidence'] = {key: own_population[key] for key in ('captureRef', 'stepId', 'grain')}
            if operator == "FORMULA_CHECK":
                from .formulas import trace_formula
                if len(items) != 1 or "factId" not in items[0]:
                    raise AnalysisError("FORMULA_TARGET", "表内公式核对需要唯一的来源目标单元格。")
                trace = trace_formula(facts, items[0]["factId"])
                result["formulaTrace"] = trace
                result["sourceFactIds"] = trace["sourceFactIds"]
                result["applicability"] = trace["applicabilityStatus"]
                check_scope = operation.get('checkScope', 'LOCAL')
                if check_scope not in ('LOCAL', 'RECURSIVE'):
                    raise AnalysisError('INVALID_CHECK_SCOPE', '公式核对范围使用 LOCAL 或 RECURSIVE。')
                result.update(checkScope=check_scope, unit=items[0].get('unit'))
                check = trace['targetLocalCheck'] if check_scope == 'LOCAL' else trace
                result["sourceConsistency"] = check['status'] if check['status'] in ('MATCH', 'MISMATCH') else 'NOT_CHECKED'
                if check['status'] == 'BLOCKED':
                    if check.get('completionReason') == 'SOURCE_VALUE_MISSING':
                        # 核对已完成与数值可用是两个条件；保留 BLOCKED，后续算子不得取其金额。
                        result.update(executionStatus='COMPLETED', valueState='NO_VALUE', value=None,
                                      completionReason='SOURCE_VALUE_MISSING', diagnostics=[{
                                          'code': 'FORMULA_SOURCE_VALUE_MISSING',
                                          'message': '来源已查完，缺少核对所需的金额。可交付构成关系并说明计算限制。'}])
                        results.append(result)
                        known[result['derivedId']] = result
                        if failure_cache is not None:
                            preceding_fingerprints.append([result['derivedId'], digest(result)])
                        continue
                    recovery = trace["recovery"]
                    if check_scope == 'LOCAL' and check.get('diagnostic'):
                        recovery = {'targetFactRef': items[0]['factId'], 'nextAction': 'CHECK_LOCAL_INPUTS',
                                    'diagnostic': check['diagnostic'],
                                    'hint': '按本层具体断点处理；不能把未读数据、冲突或显示精度不足当作真实空值。'}
                    raise AnalysisError("FORMULA_INCOMPLETE", "表内公式核对受阻，请按具体断点处理。", recovery)
                result.update(value=check['value'], meaning='captured_local_formula_arithmetic' if check_scope == 'LOCAL' else trace['meaning'])
            elif operator == 'DESCRIBE':
                from .native_analysis import describe
                result.update(describe(items, scope, operation))
            elif operator == "ARITHMETIC":
                from numeric_tools import calculate as arithmetic
                _numeric(items)
                output = arithmetic(operation.get('expression'), {f'v{i}': item['value'] for i, item in enumerate(items)}, operation.get('decimalPlaces'))
                result.update(value=output['value'], unit=None, meaning='explicit_arithmetic_not_business_rule',
                              expression=operation['expression'], rounding=output)
            elif operator == "RECONCILE":
                from .relations import reconcile
                check = reconcile(facts, scope, relations or [], operation, items)
                result.update(reconciliation=check, value=check['difference'], unit=items[0].get('unit'),
                              meaning='parent_minus_direct_children_sum', sourceConsistency=check['status'])
            elif operator in ("SORT", "RANK", "COUNT"):
                if any("factId" not in x for x in items):
                    raise AnalysisError("FACTS_REQUIRED", "该操作需要逐对象的来源事实。")
                if len({x["objectId"] for x in items}) != len(items):
                    raise AnalysisError("DUPLICATE_MEMBER", "每个对象只能选择一个可比较指标，不能重复计数。")
                valid = [x for x in items if x.get("valueState") == "PRESENT"]
                values = _numeric(valid, allow_display=operator != "RANK") if valid else []
                if operator == "RANK":
                    _comparable(items, scope, policy=comparison_policy)
                    _numeric(items)
                if operator == "COUNT":
                    result["counts"] = {"positive": sum(x > 0 for x in values), "negative": sum(x < 0 for x in values),
                                        "zero": sum(x == 0 for x in values), "unavailable": len(items) - len(valid), "observed": len(valid)}
                    result["value"] = str(len(valid))
                    result["unit"] = "项"
                else:
                    direction = operation.get("direction", "desc")
                    if direction not in ("asc", "desc"):
                        raise AnalysisError("INVALID_DIRECTION", "排序方向必须为 asc 或 desc。")
                    by_id = sorted(zip(valid, values), key=lambda pair: (pair[0]["objectId"], pair[0]["factId"]))
                    ordered = sorted(by_id, key=lambda pair: pair[1], reverse=direction == "desc")
                    result["orderedFactIds"] = [x[0]["factId"] for x in ordered]
                    result["unavailableFactIds"] = [x["factId"] for x in items if x not in valid]
                    result["meaning"] = "source_value_order" if operator == "SORT" else "comparable_metric_ranking"
                    result["direction"] = direction
            else:
                values = _numeric(items)
                rule = None
                if operator in ("SUM", "LINEAR", "CONVERT"):
                    if operator == 'SUM' and not operation.get('ruleRef') and all('factId' in item for item in items):
                        rule = source_aggregation_rule(source_facts)
                    rule = rule or registry.resolve(operation.get("ruleRef"), operator, source_facts)
                    result["ruleVersion"] = rule["version"]
                    result["ruleSource"] = rule["source"]
                _comparable(source_facts, scope, same_metric=operator in ("SUM", "DIFFERENCE", "RATIO"),
                            varying_dimensions=(rule or {}).get("varyingDimensions", ()) if operator in ('SUM', 'LINEAR') else (),
                            policy=comparison_policy or (rule or {}).get('comparability'))
                if len({item.get("unit") for item in items}) != 1 or any(item.get("unit") != source_facts[0]["unit"] for item in items):
                    raise AnalysisError("OPERAND_UNIT_CONFLICT", "运算项的计量单位与来源不一致，请分别计算。")
                value = None
                if operator == "SUM":
                    if not rule.get("additive") or not rule.get("exclusiveMembers"):
                        raise AnalysisError("ADDITIVITY_UNCONFIRMED", "规则未确认指标可加总和对象互不重叠。")
                    members = [(x["objectId"], x.get("period") if rule.get('periods') and
                                rule.get('source', '').startswith('form_calendar:') else None) for x in source_facts]
                    if len(set(members)) != len(source_facts):
                        raise AnalysisError("OVERLAPPING_MEMBERS", "存在重复对象或重叠指标。")
                    flattened = [ref for item in items for ref in item.get("sourceFactIds", [item.get("factId")])]
                    if len(flattened) != len(set(flattened)):
                        raise AnalysisError("OVERLAPPING_INPUTS", "派生运算项包含重叠的来源事实。")
                    value = precise_sum(values)
                elif operator == "DIFFERENCE":
                    if len(values) != 2:
                        raise AnalysisError("ARITY", "差额计算需要两个值。")
                    value = precise_sum([values[0], values[1].copy_negate()])
                elif operator == "RATIO":
                    if len(values) != 2 or values[1] == 0:
                        raise AnalysisError("ZERO_OR_MISSING_DENOMINATOR", "比率需要两个值且分母不能为零。")
                    places = operation.get("decimalPlaces", 8)
                    if type(places) is not int or not 0 <= places <= 16:
                        raise AnalysisError("INVALID_ROUNDING", "比率精度必须在零到十六位之间。")
                    with localcontext() as context:
                        context.prec = 512
                        value = (values[0] / values[1]).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
                    result["rounding"] = {"mode": "ROUND_HALF_UP", "decimalPlaces": places}
                    result["ratioMeaning"] = "signed_net_ratio" if any(decimal_value(f["value"]) < 0 for f in source_facts) else "ratio"
                elif operator == "LINEAR":
                    terms = rule.get("terms", [])
                    if len(terms) != len(items) or not terms:
                        raise AnalysisError("FORMULA_INCOMPLETE", "构成公式的必需项不齐。")
                    products = []
                    with localcontext() as context:
                        context.prec = 512
                        for item, number, term in zip(items, values, terms):
                            if not term.get("match") or any(_field(item, k) != v for k, v in term["match"].items()):
                                raise AnalysisError("FORMULA_INPUT_MISMATCH", "构成项不符合已登记公式。")
                            products.append(number * decimal_value(term["coefficient"]))
                    value = precise_sum(products)
                    result["meaning"] = "arithmetic_composition_not_business_cause"
                elif operator == "CONVERT":
                    if len(values) != 1 or source_facts[0]["unit"] != rule.get("fromUnit"):
                        raise AnalysisError("CONVERSION_UNCONFIRMED", "换算缺少适用原单位。")
                    with localcontext() as context:
                        context.prec = 512
                        value = values[0] * decimal_value(rule["factor"])
                    if not rule.get("toUnit"):
                        raise AnalysisError("CONVERSION_UNCONFIRMED", "换算缺少目标单位。")
                result["value"] = decimal_text(value)
                result["unit"] = rule["toUnit"] if operator == "CONVERT" else "比值" if operator == "RATIO" else source_facts[0]["unit"]
            result["calculationValidation"] = "PASS"
            result["executionStatus"] = "COMPLETED"
            result["valueState"] = "PRESENT" if result["value"] is not None else "NOT_APPLICABLE"
            result["precision"] = "derived_decimal"
        except AnalysisError as exc:
            result["diagnostics"] = [exc.as_dict()]
            if operator == 'SUM' and exc.code == 'RULE_REQUIRED' and not operation.get('ruleRef') and result.get('inputRefs'):
                from .comparability import member_dimensions
                from .native_analysis import _monthly_observations
                if all('factId' in item for item in items) and _monthly_observations(items, member_dimensions(items, scope)):
                    result['diagnostics'][0]['details'] = {
                        'hint': '这组输入是同一口径的逐月观测值。若要计算所选月份的累计数，可改为 DESCRIBE 并引用 sum。'
                                '修订原工作项时绑定同一组来源，填写 revisionReason。业务规则汇总仍须提供适用规则。',
                        'observedSubtotal': {**operation, 'operator': 'DESCRIBE'}, 'field': 'sum'}
            if failure_cache is not None and exc.code in {
                    'INVALID_OPERATION_ARGUMENT', 'INVALID_OPERATION_INPUTS', 'INVALID_SCALAR_REFERENCE',
                    'ARITHMETIC_INPUTS', 'UNKNOWN_ARITHMETIC_VARIABLE', 'UNUSED_ARITHMETIC_INPUT',
                    'INVALID_EXPRESSION', 'DUPLICATE_INPUT', 'RULE_REQUIRED'}:
                failure_cache[failure_key] = deepcopy(result['diagnostics'][0])
                while len(failure_cache) > 32:
                    failure_cache.pop(next(iter(failure_cache)))
            if operator == 'RANK' and exc.code == 'UNIT_UNCONFIRMED':
                result['diagnostics'][0]['details'] = {
                    'nextAction': 'CHOOSE_ORDER_MEANING',
                    'hint': '仅按来源数值从高到低展示时，将该运算显式改为 SORT 后重建；需要可比业务排名时先补齐来源单位/缩放。不能手抄顺序代替未完成的运算。',
                    'sourceSortOperation': {**deepcopy(operation), 'operator': 'SORT'},
                }
            result["executionStatus"] = "BLOCKED"
            result["valueState"] = "FAILED"
        results.append(result)
        known[result["derivedId"]] = result
        if failure_cache is not None:
            preceding_fingerprints.append([result['derivedId'], digest(result)])
    return results

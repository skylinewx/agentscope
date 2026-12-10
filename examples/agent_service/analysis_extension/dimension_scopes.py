"""Business dimension ranges: retain explicit intent, never promote opening defaults to user scope."""
from copy import deepcopy
import re

from .models import AnalysisError, digest


def concept(value):
    value = re.sub(r'\s+', '', str(value)).casefold()
    if value in ('单位', '机构', '组织机构', '公司', '企业', '组织', '集团', 'md_org'):
        return '组织机构'
    if value in ('情景', '场景', '本期情景', 'md_scene'):
        return '情景'
    if value in ('时期', '期间', 'datatime'):
        return '时期'
    return value


STANDARD_FIELDS = {'组织机构': 'population', '情景': 'scenario', '时期': 'period'}


def scenario_name(value):
    """Match the budget application's three standard scenario captions and codes."""
    plain = (value or '').strip().upper().removesuffix('数').removesuffix('值')
    return {'FORECAST': '预计', '预计完成': '预计', 'ACTUAL': '实际', 'BUDGET': '预算'}.get(plain, plain)


def current_organization(scope, question):
    """Keep literal search terms; only the native organization catalog resolves their identity."""
    if (concept(scope.get('dimensionHint')) != '组织机构' or scope.get('confirmedSource')
            or scope.get('targetIds') or not question):
        return False
    selector = scope.get('selector') or {}
    if selector.get('where') or selector.get('type') not in ('VALUES', 'HIERARCHY', 'ALL'):
        return False
    terms = selector_evidence(selector)
    if len(terms) == 1 and terms[0] not in question and terms[0].endswith('集团'):
        bare = re.search(r'(?:^|查询|查|看|一下|下|本|该|全|分析|对)集团(?=的|本级|范围|$)', question)
        if bare:
            if selector.get('type') == 'VALUES':
                selector['members'] = ['集团']
            elif selector.get('rootText'):
                selector['rootText'] = '集团'
            terms = selector_evidence(selector)
    if terms and all(term and term in question for term in terms):
        return True
    return not terms and selector.get('type') in ('HIERARCHY', 'ALL') and bool(re.search(
        r'(?:所有|全部|各|全|[一二三四五六七八九十0-9]+级|直属|下属|下级)(?:的)?(?:组织机构|机构|单位|企业|公司|集团)', question))


def _scope_aliases(record):
    return {concept(record['draft']['dimensionHint'])} | {
        concept(alias) for alias in record.get('dimensionAliases', [])} | {
        concept(binding.get('dimCode', binding.get('dimensionCode')))
        for binding in record.get('bindings', [])
        if binding.get('dimCode', binding.get('dimensionCode'))}


def _compound_metric_record(state):
    """A metric label may include the separately bound scenario from the same native query."""
    from .condition_context import SYSTEM_DIMENSIONS
    prior = state.get('previousQueryIntent', {})
    metric, scenario = prior.get('metric'), prior.get('scenario')
    current = state.get('queryIntent') or {}
    if not (metric and scenario and current.get('metric')) or current.get('scenario', scenario) != scenario:
        return None
    records = state.get('inheritedDimensionScopes', [])
    scene_sources, candidates = set(), []
    for record in records:
        source = (record.get('confirmedSource') or {}).get('executionId')
        selector = record['draft']['selector']
        if (not source or not record.get('conditionId') or record.get('ambiguousScope')
                or selector.get('type') != 'VALUES' or len(selector.get('members', [])) != 1):
            continue
        codes = {b.get('dimCode') or b.get('dimensionCode') for b in record.get('bindings', [])}
        member = selector['members'][0]
        if codes == {'MD_SCENE'} and member == scenario:
            scene_sources.add(source)
        elif (codes and None not in codes and not codes & SYSTEM_DIMENSIONS and member
              and metric in (member + scenario, scenario + member)
              and current['metric'] not in (member, member + scenario, scenario + member)):
            candidates.append((source, record))
    matched = [r for source, r in candidates if source in scene_sources]
    if len(matched) != 1:
        return None
    aliases = _scope_aliases(matched[0])
    # A dimension-wide change cannot represent a replacement of only one of two
    # independently selected conditions in that dimension.
    return None if any(r is not matched[0] and aliases & _scope_aliases(r) for r in records) else matched[0]


def recover_metric_proof(turn):
    """Read a pre-existing session's original receipt once when a compound metric changes."""
    state = turn.state
    if 'metric' not in (*state.get('followupContext', {}).get('changedFields', []), *state.get('basePendingChanges', [])):
        return
    record = _compound_metric_record(state)
    if not record or 'metricTargetLabels' in record or not record.get('captureRef'):
        return
    try:
        capture = turn.service.store.get_capture(turn.service.owner, record['captureRef'])
    except AnalysisError as error:
        if error.code != 'NOT_FOUND':
            raise
        return
    from .condition_context import native_records
    receipt = turn.service.sources.for_capture(capture).raw_receipt(capture['response'])
    source = next((r for r in native_records(receipt, record['captureRef'])
                   if r['conditionId'] == record['conditionId']), {})
    record['metricTargetLabels'] = source.get('metricTargetLabels', [])


def _declared_changes(state):
    """Both public change declarations must release the same inherited conditions."""
    context = state.get('followupContext', {})
    fields = set(context.get('changedFields', [])) | set(state.get('basePendingChanges', []))
    dimensions = {concept(value) for value in context.get('changedDimensions', []) + state.get('basePendingDimensions', [])}
    if 'metric' in fields:
        metric_record = _compound_metric_record(state)
        if metric_record and state['previousQueryIntent']['metric'] in metric_record.get('metricTargetLabels', ()):
            dimensions.update(_scope_aliases(metric_record))
    for record in state.get('inheritedDimensionScopes', []):
        aliases = _scope_aliases(record)
        prior = state.get('previousQueryIntent', {})
        draft = record.get('draft', {})
        phrases = {draft.get('sourceText')} | set((draft.get('selector') or {}).get('members', []))
        if any(prior.get(field) is not None and prior.get(field) in phrases for field in fields):
            dimensions |= aliases
        if dimensions & aliases:
            dimensions |= aliases
    fields |= {field for dimension, field in STANDARD_FIELDS.items() if dimension in dimensions}
    dimensions |= {dimension for dimension, field in STANDARD_FIELDS.items() if field in fields}
    return fields, dimensions


def changed_fields(state):
    return _declared_changes(state)[0]


def changed_dimensions(state):
    return _declared_changes(state)[1]


def retained_scopes(state):
    """Keep confirmed base conditions of an unfinished task, excluding explicit changes."""
    changes = changed_dimensions(state)
    return [deepcopy(item) for item in state.get('inheritedDimensionScopes', []) if not changes & _scope_aliases(item)]


def scope_identity(record):
    """Metadata identity, not a display label, separates dimension conditions."""
    roles = {(str(b.get('dimCode', b.get('dimensionCode', ''))),
              str(b.get('valueDomain', b.get('baseDataCode', '')))) for b in record.get('bindings', [])}
    return tuple(sorted(roles)) if roles else (('legacy', concept(record['draft']['dimensionHint'])),)


def condition_history(state, actual):
    """Relaxation is local to a query; explicit replacement/clear changes history."""
    records = retained_scopes(state)
    for item in actual:
        identity = scope_identity(item)
        # A current explicit confirmation replaces prior choices in that dimension.
        # An inherited execution only refreshes its proof, never its confirmation age.
        same = [old for old in records if scope_identity(old) == identity]
        if state.get('conditionTurn') is not None and item.get('confirmedTurn') == state['conditionTurn']:
            records = [old for old in records if scope_identity(old) != identity
                       or old.get('confirmedTurn') == item.get('confirmedTurn')]
        elif any((old.get('confirmedTurn') or 0) > (item.get('confirmedTurn') or 0) for old in same):
            continue
        records = [old for old in records if not (scope_identity(old) == identity
                   and old['draft']['selector'] == item['draft']['selector'])]
        records.append(deepcopy(item))
    return records


def _confirmed_member_groups(matches):
    """Separate distinct dimensions; one term with multiple roles stays ambiguous."""
    roles_by_term, groups = {}, {}
    for member in matches:
        role = (member.get('dimensionCode'), member.get('baseDataCode'))
        roles_by_term.setdefault(member['term'], set()).add(role)
        groups.setdefault(role, []).append(member)
    for role, members in groups.items():
        if all(len(roles_by_term[member['term']]) == 1 for member in members):
            # A single member gives a precise source reference even when its
            # enclosing phrase also contains another dimension such as scene.
            # A multi-member phrase can retain its existing whole-phrase proof
            # only when that proof has a single dimension role.
            if len(groups) == 1 or len({member['term'] for member in members}) == 1:
                yield role, members


def remember(turn, capture):
    if capture.get('originalToolName') != 'execute_budget_query':
        return
    receipt = turn.service.sources.for_capture(capture).raw_receipt(capture['response'])
    if receipt.get('status') not in ('SUCCEEDED', 'PARTIAL'):
        return
    from .condition_context import effective_request, native_records
    request = effective_request(capture.get('request', {}), receipt.get('data') or {})
    draft = request.get('intentDraft') or {}
    scopes = draft.get('dimensionScopes', [])
    data = receipt.get('data') or {}
    targets = draft.get('targets', [])
    if 'conditionState' in data:
        history = native_records(receipt, capture['captureRef'])
        turn.state.setdefault('nativeConditionHistory', {})[capture['captureRef']] = history
        actual = set(data['conditionState']['active'])
        records = [record for record in history if record['conditionId'] in actual]
    else:
        # Existing captures predate native condition snapshots. Preserve their scope
        # proofs for factual follow-ups without assigning a new confirmation turn.
        records = _legacy_scopes(receipt, capture, draft, scopes, data, targets)
    context = receipt.get('context') or {}
    catalog = [capture.get('connectionFingerprint'), context.get('sourceId'),
               context.get('snapshotId'), context.get('schemaHash')]
    if all(isinstance(part, str) and part for part in catalog):
        for record in records:
            record['memberCatalog'] = catalog
    turn.state.setdefault('dimensionScopeCaptures', {})[capture['captureRef']] = records
    if (capture.get('request', {}).get('conditionContext') or {}).get('omitted'):
        turn.state.setdefault('conditionEffectiveScopes', {})[capture['captureRef']] = [
            {key: deepcopy(value) for key, value in result.get('context', {}).items()
             if key in ('taskName', 'formName', 'period', 'effectiveDimensions', 'dataPeriodSelection')}
            for result in data.get('resultSets', [])]
    period = {key: deepcopy(value) for key, value in request.get('scope', {}).items()
              if key in ('periodCode', 'periodRequest')}
    native_period = next((row.get('systemRequest') for row in records if row.get('scopeField') == 'period'), None)
    if native_period and native_period.get('scope'):
        turn.state.setdefault('systemRequestCaptures', {})[capture['captureRef']] = deepcopy(native_period)
    elif period:
        turn.state.setdefault('systemRequestCaptures', {})[capture['captureRef']] = {
            'scope': period, 'periodTexts': list(dict.fromkeys(t['periodText'] for t in targets if t.get('periodText')))}


def _legacy_scopes(receipt, capture, draft, scopes, data, targets):
    bindings = data.get('scopeResolution', [])
    records = []
    target_ids = {target['id'] for target in draft.get('targets', [])}
    for scope in scopes:
        confirmed = [item for item in bindings if item.get('id') == scope.get('id') and item.get('status') == 'RESOLVED']
        if not confirmed:
            continue
        records.append({'draft': deepcopy(scope), 'bindings': deepcopy(confirmed),
                        'captureRef': capture['captureRef'],
                        'confirmedSource': {'executionId': receipt.get('executionId'), 'scopeId': scope['id'],
                                            'contextId': receipt.get('context', {}).get('contextId'), 'querySessionId': receipt.get('querySessionId')},
                        'appliesToAllTargets': not scope.get('targetIds') or set(scope['targetIds']) == target_ids})
    # Metadata-confirmed common target phrases and shared phrases have the same
    # status. Where the model placed a product/expense word cannot decide whether
    # it belongs to the history. Opening defaults never become explicit conditions.
    catalog = data.get('dimensionCatalog', [])
    represented = {binding.get('dimCode') for record in records for binding in record['bindings']}
    common = set.intersection(*({p.get('text') for p in target.get('businessPhrases', [])} for target in targets)) if targets else set()
    phrases = {p['text']: p for p in draft.get('sharedConditions', [])}
    for target in targets:
        phrases.update({p['text']: p for p in target.get('businessPhrases', []) if p.get('text') in common})
    for phrase in phrases.values():
        texts = {phrase.get('text')} | {part for parts in phrase.get('alternatives', []) for part in parts}
        matches = [member for result in data.get('resultSets', []) for member in result.get('resolvedTerms', [])
                   if member.get('term') in texts]
        for (code, domain), members in _confirmed_member_groups(matches):
            if code in represented:
                continue
            labels = {entry['label'] for entry in catalog if entry.get('dimCode') == code and entry.get('valueDomain') == domain}
            if code == 'MD_ORG':
                labels = {'组织机构'}
            if len(labels) != 1:
                continue
            # Inherit the metadata-confirmed member, not the surrounding metric
            # phrase. Keep the original quote so the source can verify its origin.
            matched_terms = {member['term'] for member in members}
            reference_term = next(iter(matched_terms)) if len(matched_terms) == 1 else phrase['text']
            item = {'id': 'shared-' + digest([code, domain, phrase])[:16], 'dimensionHint': next(iter(labels)),
                    'sourceText': phrase['sourceText'], 'targetIds': [],
                    'selector': {'type': 'VALUES', 'members': [reference_term]}}
            records.append({'draft': item, 'bindings': deepcopy(members), 'captureRef': capture['captureRef'],
                            'confirmedSource': {'executionId': receipt.get('executionId'), 'sharedTerm': reference_term,
                                                'contextId': receipt.get('context', {}).get('contextId'), 'querySessionId': receipt.get('querySessionId')},
                            'appliesToAllTargets': True, 'basis': 'EXPLICIT_SHARED_CONDITION'})
    for record in records:
        roles = {(binding.get('dimCode', binding.get('dimensionCode')),
                  binding.get('valueDomain', binding.get('baseDataCode'))) for binding in record['bindings']}
        record['dimensionAliases'] = sorted({record['draft']['dimensionHint']} | {
            alias for entry in catalog if (entry.get('dimCode'), entry.get('valueDomain')) in roles
            for alias in [entry.get('label'), entry.get('dimCode'), *entry.get('names', [])] if alias})
    return records


def _global_member_key(record):
    """Identify the same confirmed scope in condition snapshots and resolved business terms."""
    source = record.get('confirmedSource') or {}
    selector = record['draft']['selector']
    bindings = record.get('bindings') or []
    if (not record.get('appliesToAllTargets') or set(selector) != {'type', 'members'}
            or selector['type'] != 'VALUES' or not source.get('contextId') or not source.get('querySessionId')
            or not bindings):
        return None
    members = set()
    for binding in bindings:
        dimension = binding.get('dimCode') or binding.get('dimensionCode')
        domain = binding.get('valueDomain') or binding.get('baseDataCode')
        if not dimension or not domain:
            return None
        condition = binding.get('condition')
        if condition is None:
            # Shared terms in form/material receipts carry the native member directly.
            if (record.get('basis') != 'EXPLICIT_SHARED_CONDITION' or not source.get('executionId')
                    or not source.get('sharedTerm') or source['sharedTerm'] != binding.get('term')
                    or binding.get('titleFallback')):
                return None
            condition = {'dimCode': dimension, 'values': [binding.get('objectCode')]}
        values = condition.get('values')
        if (condition.get('dimCode') != dimension or not isinstance(values, list) or not values
                or not all(isinstance(v, str) and v for v in values)):
            return None
        members.add((dimension, domain, digest({**condition, 'values': sorted(values)})))
    # Independent reads can confirm the same member in the same published catalog.
    # Older receipts without catalog provenance are comparable within their read session.
    catalog = record.get('memberCatalog')
    if isinstance(catalog, (list, tuple)) and len(catalog) == 4 and all(isinstance(v, str) and v for v in catalog):
        return 'catalog', tuple(catalog), tuple(sorted(members))
    return 'session', source['contextId'], source['querySessionId'], tuple(sorted(members))


def _confirmation_rank(record):
    return record.get('confirmedTurn') or 0, bool(record.get('conditionId'))


def _restore_member_proofs(records):
    """Resolve persisted ambiguity only when every alternative proves the same global member."""
    if not any(r.get('ambiguousScope') for r in records):
        return records
    groups = {}
    for record in records:
        groups.setdefault(scope_identity(record), []).append(record)
    result = []
    for choices in groups.values():
        if len(choices) > 1 and all(r.get('ambiguousScope') for r in choices):
            keys = {_global_member_key(r) for r in choices}
            if len(keys) == 1 and None not in keys:
                result.append({**max(choices, key=_confirmation_rank), 'ambiguousScope': False})
                continue
        result.extend(choices)
    return result


def snapshot(state, captures):
    """Only scopes shared by the selected source captures become an unambiguous follow-up anchor."""
    by_concept = {}
    for ref in dict.fromkeys(captures):
        for record in state.get('dimensionScopeCaptures', {}).get(ref, []):
            key = scope_identity(record)
            choices = by_concept.setdefault(key, {})
            selector = (_global_member_key(record) or record.get('conditionId')
                        or (record.get('confirmedSource') or {}).get('scopeId')
                        or digest(record['draft']['selector']))
            if selector not in choices or _confirmation_rank(record) > _confirmation_rank(choices[selector]):
                choices[selector] = record
    result = []
    for records in by_concept.values():
        for record in records.values():
            item = deepcopy(record)
            if len(records) > 1:
                item['ambiguousScope'] = True
            result.append(item)
    return result


def _new_query_scopes(records, scopes, question):
    """Check ambiguity among conditions applicable to this query, retaining every source in history."""
    applicable = []
    omitted = set()
    counts = {}
    for record in records:
        if record.get('scopeField') == 'period':
            continue
        role = scope_identity(record)
        key = record.get('conditionId')
        if key and record.get('appliesToAllTargets') is False:
            selector = record['draft']['selector']
            selected = any(
                (scope.get('confirmedSource') or {}).get('scopeId') == key or
                (scope.get('targetIds') and not (scope.get('confirmedSource') or {}).get('scopeId')
                 and concept(scope.get('dimensionHint')) in _scope_aliases(record)
                 and scope.get('selector') == selector) for scope in scopes)
            if not selected and not any(term and term in question for term in selector_evidence(selector)):
                omitted.add(role)
                continue
        counts[role] = counts.get(role, 0) + 1
        applicable.append((role, record))
    return [{**record, 'ambiguousScope': False} if role in omitted and counts[role] == 1 else record
            for role, record in applicable]


def _confirmed_scenario_operand(scope, records, question):
    """Resolve an explicitly chosen operand to one previously returned dimension member."""
    selector = scope.get('selector') or {}
    members = selector.get('members') or []
    if (scope.get('confirmedSource') or concept(scope.get('dimensionHint')) != '情景'
            or set(selector) != {'type', 'members'} or selector.get('type') != 'VALUES' or len(members) != 1):
        return None
    member = members[0]
    if not isinstance(member, str) or not member:
        return None
    name = scenario_name(member)
    if member not in question and (not name or name not in question):
        return None
    matches = []
    identities = set()
    for record in records:
        proof = record.get('confirmedSource') or {}
        if not all(proof.get(key) for key in ('executionId', 'querySessionId', 'contextId', 'scopeId')):
            continue
        old = record['draft']['selector']
        if old != selector:
            continue
        bindings = record.get('bindings') or []
        if not bindings or any(
                b.get('dimCode') != 'MD_SCENE' or not b.get('valueDomain')
                or len(b.get('condition', {}).get('values', [])) != 1
                or not isinstance(b['condition']['values'][0], str) or not b['condition']['values'][0]
                for b in bindings):
            continue
        identities.update((b['valueDomain'], b['condition']['values'][0]) for b in bindings)
        matches.append(record)
    if len(identities) == 1:
        return max(matches, key=lambda r: r.get('confirmedTurn') or 0)


def names_multiple_confirmed_scenarios(records, question):
    """A previous scalar cannot describe both requested operands of one native scenario domain."""
    choices = {}
    for record in records:
        role = scope_identity(record)
        if {code for code, _ in role} != {'MD_SCENE'}:
            continue
        choices.setdefault(role, []).append(record)
    for group in choices.values():
        names = set()
        for record in group:
            scope = record['draft']
            if _confirmed_scenario_operand(scope, group, question):
                names.add(scenario_name(scope['selector']['members'][0]))
                if len(names) > 1:
                    return True
    return False


def _current_scope_coverage(records, scopes, targets, question, target_phrases=None):
    """Map current, evidenced choices to their metadata role and target, before applying history."""
    roles = {}
    for record in records:
        roles.setdefault(scope_identity(record), []).append(record)
    covered = {}
    for scope in scopes:
        hint = concept(scope.get('dimensionHint'))
        matches = [role for role, rows in roles.items() if any(hint in _scope_aliases(row) for row in rows)]
        if len(matches) != 1:
            continue
        role = matches[0]
        selector = scope.get('selector') or {}
        proof = scope.get('confirmedSource')
        quote = scope.get('sourceText') or ''
        # Native scenario selectors can arrive without a quote. The language binder
        # anchors their actual member words in the question after scope inheritance.
        if not quote and {code for code, _ in role} == {'MD_SCENE'}:
            quote = question
        same = [r for r in roles[role] if r['draft']['selector'] == selector]
        # The public tool accepts selectors without sourceText. A named target can
        # supply the verbatim evidence for its own previously confirmed member.
        selected_ids = scope.get('targetIds') or []
        members = selector.get('members') or []
        if (not quote and not proof and same and target_phrases and selected_ids and len(members) == 1
                and members[0] in question and all(members[0] in target_phrases.get(t, ()) for t in selected_ids)):
            quote = members[0]
        if proof:
            valid = any(r.get('confirmedSource') == proof for r in same)
        else:
            terms = selector_evidence(selector)
            valid = (set(selector) == {'type', 'members'} and selector['type'] == 'VALUES'
                     and terms and quote and quote in question and (
                         all(term and term in quote for term in terms)
                         or any(r['draft'].get('sourceText') == quote for r in same)))
            # Request inheritance checks the operands before the native proofs are attached.
            if not valid and {code for code, _ in role} == {'MD_SCENE'}:
                valid = _confirmed_scenario_operand(scope, same, question) is not None
        if valid:
            selected = set(scope.get('targetIds') or targets)
            if selected <= targets:
                for target in selected:
                    covered.setdefault(role, {}).setdefault(target, []).append(scope)
    return covered


def _single_bound_member(record, dimension):
    codes = set()
    for binding in record.get('bindings', ()):
        condition = binding.get('condition') or {}
        values = condition.get('values') or []
        if (not binding.get('valueDomain') or set(condition) != {'dimCode', 'values'}
                or condition['dimCode'] != dimension or len(values) != 1
                or not isinstance(values[0], str) or not values[0]):
            return False
        codes.add(values[0])
    return len(codes) == 1


def _named_target_scopes(records, target_phrases, current, question, changes):
    """Reuse an unambiguous, previously bound member only for the target that names it."""
    from .condition_context import SYSTEM_DIMENSIONS
    by_name = {}
    for record in records:
        selector = record['draft']['selector']
        members = selector.get('members') or []
        if set(selector) == {'type', 'members'} and selector['type'] == 'VALUES' and len(members) == 1:
            by_name.setdefault(members[0], []).append(record)

    selected = {}
    for target, phrases in target_phrases.items():
        matches = [record for name in phrases if name and name in question for record in by_name.get(name, ())]
        for record in matches:
            name = record['draft']['selector']['members'][0]
            role = scope_identity(record)
            if (not record.get('ambiguousScope') or len(by_name[name]) != 1 or len(role) != 1
                    or role[0][0] in SYSTEM_DIMENSIONS or sum(scope_identity(r) == role for r in matches) != 1):
                continue
            aliases = _scope_aliases(record)
            if changes & aliases or any(concept(s.get('dimensionHint')) in aliases and
                                        (not s.get('targetIds') or target in s['targetIds']) for s in current):
                continue
            source = record.get('confirmedSource') or {}
            if (not all(source.get(k) for k in ('executionId', 'querySessionId', 'contextId', 'scopeId'))
                    or source['scopeId'] != record.get('conditionId') or not _single_bound_member(record, role[0][0])):
                continue
            key = record['conditionId']
            if key not in selected:
                selected[key] = {**deepcopy(record['draft']), 'id': key,
                                 'confirmedSource': deepcopy(source), 'targetIds': []}
            selected[key]['targetIds'].append(target)
    return list(selected.values())


def scenario_target_choices(records, draft, question):
    """Current scenario operands belong to their own targets; the native resolver chooses the member codes."""
    roles = {}
    for record in records:
        role = scope_identity(record)
        if {code for code, _ in role} == {'MD_SCENE'}:
            roles.setdefault(role, set()).update(selector_evidence(record['draft']['selector']))
    if len(roles) != 1:
        return {}
    role, historical = next(iter(roles.items()))
    selected = set()
    targets = {t['id'] for t in draft.get('targets', [])}
    scopes = _current_scope_coverage([r for r in records if scope_identity(r) == role],
                                     draft.get('dimensionScopes', []), targets, question)
    selected.update(scopes.get(role, {}))
    selected.update(declared_scenario_targets(draft, question, historical))
    return {role: selected} if selected else {}


def declared_scenario_targets(draft, question, known=()):
    """Target ownership in the current tool request, independent of how a previous receipt stored its scene."""
    targets = {t['id'] for t in draft.get('targets', [])} or {'*'}

    def is_scene(phrase):
        text = phrase.get('text') or ''
        quote = phrase.get('sourceText') or question
        if not text or not quote or quote not in question:
            return False
        operand = re.fullmatch(r'(预算|实际|预计)(?:数|值)?', text)
        return (text in known and text in quote) or bool(operand and operand[1] in quote)

    if any(is_scene(p) for p in draft.get('sharedConditions', [])):
        return targets
    selected = {t['id'] for t in draft.get('targets', []) if any(is_scene(p) for p in t.get('businessPhrases', []))}
    for scope in draft.get('dimensionScopes', []):
        if concept(scope.get('dimensionHint')) == '情景':
            members = selector_evidence(scope.get('selector') or {})
            quote = scope.get('sourceText') or ''
            if members and (all(member in question for member in members) or
                            quote and quote in question and all(member in known for member in members)):
                selected.update(scope.get('targetIds') or targets)
    return selected


def _form_metric_locators(turn, records, request):
    """A form-qualified metric resolves its own row in that form's value domain."""
    from .condition_context import SYSTEM_DIMENSIONS, _metric_target_labels
    scope, draft = request.get('scope') or {}, request.get('intentDraft') or {}
    if not (scope.get('formNames') or scope.get('formCodes')) or (request.get('basis') or {}).get('kind', 'INTENT') != 'INTENT':
        return set()
    targets = [{p['text'] for p in target.get('businessPhrases', []) if p.get('text')}
               for target in draft.get('targets', [])]
    terms = set.intersection(*targets) if targets else set()
    candidates = {}
    for record in records:
        selector = record['draft']['selector']
        members = selector.get('members') or []
        if (set(selector) != {'type', 'members'} or selector['type'] != 'VALUES' or len(members) != 1
                or members[0] not in terms or not record.get('captureRef') or not record.get('conditionId')):
            continue
        bindings = record.get('bindings') or []
        if not bindings or any(not b.get('valueDomain') or b.get('dimCode') in SYSTEM_DIMENSIONS
                               or set(b.get('condition', {})) != {'dimCode', 'values'}
                               or len(b['condition']['values']) != 1 for b in bindings):
            continue
        keys = {(b['valueDomain'], b['condition']['values'][0]) for b in bindings}
        candidates.setdefault((record['captureRef'], members[0]), {})[record['conditionId']] = keys

    locators = set()
    for (ref, term), conditions in candidates.items():
        keys = set.union(*conditions.values())
        if len({domain for domain, _ in keys}) < 2:
            continue
        try:
            capture = turn.service.store.get_capture(turn.service.owner, ref)
        except AnalysisError as error:
            if error.code != 'NOT_FOUND':
                raise
            continue
        data = turn.service.sources.for_capture(capture).raw_receipt(capture['response']).get('data') or {}
        headers = _metric_target_labels(data)
        for target in data.get('targets', []):
            for clause in target.get('allOf', []):
                if clause.get('term') != term:
                    continue
                choices = {(m.get('baseDataCode'), m.get('objectCode')) for m in clause.get('anyOf', [])}
                if (choices == keys and len(choices) == len({domain for domain, _ in choices})
                        and any((domain, member) in choices and target.get('label') in labels
                                for (_, domain, member), labels in headers.items())):
                    locators.update(conditions)
    return locators


def _legacy_projected_scopes(turn, records, axes):
    """Find projected scopes whose older session index kept only the original receipt reference."""
    candidates = {}
    for record in records:
        ref = record.get('captureRef')
        scope_id = (record.get('confirmedSource') or {}).get('scopeId')
        if ref and scope_id and not record.get('bindings'):
            candidates.setdefault(ref, set()).add(scope_id)
    matched = set()
    for ref, scope_ids in candidates.items():
        try:
            capture = turn.service.store.get_capture(turn.service.owner, ref)
        except AnalysisError as error:
            if error.code != 'NOT_FOUND':
                raise
            continue
        if not capture.get('response'):
            continue
        receipt = turn.service.sources.for_capture(capture).raw_receipt(capture['response'])
        resolutions = (receipt.get('data') or {}).get('scopeResolution', [])
        for scope_id in scope_ids:
            codes = {item.get('dimCode') for item in resolutions
                     if item.get('id') == scope_id and item.get('status') == 'RESOLVED'}
            if len(codes) == 1 and codes <= axes:
                matched.add((ref, scope_id))
    return matched


def inherit(turn, request, *, current_scenarios=None):
    context = turn.state.get('followupContext', {})
    if context.get('mode', 'CONTINUE') not in ('CONTINUE', 'NEW'):
        return request
    previous = _restore_member_proofs(deepcopy(turn.state.get('inheritedDimensionScopes', [])))
    intent_basis = (request.get('basis') or {}).get('kind', 'INTENT') == 'INTENT'
    new_context = context.get('mode') == 'NEW' and intent_basis
    if new_context:
        from .condition_context import history_sources
        previous = [*[item for item in previous if not item.get('conditionId')],
                    *history_sources(turn.state, previous).values()]
    # Index migration uses the original capture; a historical quote is never
    # rewritten into the current question when the active native session changes.
    turn.state['inheritedDimensionScopes'] = previous
    cohort = set((request.get('basis') or {}).get('memberDimensions', []))
    if not previous:
        return request
    changes = changed_dimensions(turn.state)
    draft = request.setdefault('intentDraft', {})
    scopes = draft.setdefault('dimensionScopes', [])
    for scope in scopes:
        current_organization(scope, request.get('question', ''))
    current = list(scopes)
    inherited_text = []
    question = request.get('question', '')
    targets = draft.get('targets') or []
    # Per-target histories have no owner in a fresh, explicitly named target. Common history
    # stays available for the native locator, including when the conversation itself continues.
    named_targets = bool(targets) and all(any(p.get('text') and p['text'] in question
                                               for p in t.get('businessPhrases', [])) for t in targets)
    independent = new_context or (intent_basis and named_targets and not context.get('contextRefs')
                                  and not turn.state.get('adoptedInputs'))
    applicable = _new_query_scopes(previous, scopes, request.get('question', '')) if independent else previous
    if cohort:
        replaced = _legacy_projected_scopes(turn, applicable, cohort)
        applicable = [r for r in applicable
                      if (r.get('captureRef'), (r.get('confirmedSource') or {}).get('scopeId')) not in replaced]
    form_locators = _form_metric_locators(turn, applicable, request)
    applicable = [r for r in applicable if r.get('conditionId') not in form_locators]
    for item in current:
        known = _confirmed_scenario_operand(item, applicable, question)
        if known and not changes.intersection(_scope_aliases(known)):
            item.update(confirmedSource=deepcopy(known['confirmedSource']), sourceText=known['draft']['sourceText'])
    target_ids = {t['id'] for t in targets} or {'*'}
    target_phrases = {t['id']: {p.get('text') for p in t.get('businessPhrases', [])} for t in targets}
    if intent_basis and any(r.get('ambiguousScope') for r in applicable):
        inferred = _named_target_scopes(applicable, target_phrases, current, question, changes)
        scopes.extend(inferred)
        current.extend(inferred)
    coverage = _current_scope_coverage(applicable, current, target_ids, question, target_phrases)
    if current_scenarios is None:
        current_scenarios = scenario_target_choices(applicable, draft, question)
    for role, chosen in current_scenarios.items():
        for target in chosen & target_ids:
            coverage.setdefault(role, {}).setdefault(target, [])
    for record in applicable:
        if record.get('scopeField') == 'period':
            continue
        if ((request.get('basis') or {}).get('kind') == 'MEMBERS'
                and record.get('conditionId') in turn.state.get('memberBasisTargetScopes', ())):
            # The new targets resolve their own coordinates. Explicit scopes already in the draft are preserved.
            continue
        old = record['draft']
        key = concept(old['dimensionHint'])
        aliases = _scope_aliases(record)
        if cohort & {binding.get('dimCode', binding.get('dimensionCode')) for binding in record.get('bindings', [])}:
            continue
        if changes & aliases:
            continue
        if (record.get('appliesToAllTargets') and '组织机构' in aliases
                and any(current_organization(item, request.get('question', '')) for item in scopes)):
            continue
        role = scope_identity(record)
        explicit = coverage.get(role, {})
        if any(len(choices) > 1 for choices in explicit.values()):
            raise AnalysisError('FOLLOWUP_DIMENSION_SCOPE_CONFLICT', '同一取值目标的维度范围存在重复声明。',
                                {'dimensionHint': old['dimensionHint'], 'targetIds': sorted(explicit)})
        if record.get('ambiguousScope'):
            unresolved = target_ids - explicit.keys()
            if not unresolved:
                continue
            candidates = [{'sourceText': r['draft']['sourceText'], 'selector': r['draft']['selector'],
                           'source': r.get('confirmedSource'), 'targetIds': r['draft'].get('targetIds', [])}
                          for r in applicable if scope_identity(r) == role]
            raise AnalysisError('FOLLOWUP_DIMENSION_SCOPE_AMBIGUOUS',
                '这些取值目标在同一维度有不同范围。请按目标选择已有来源，或填写本轮原话支持的范围。',
                {'dimensionHint': old['dimensionHint'], 'targetIds': sorted(unresolved), 'choices': candidates})
        proof = record.get('confirmedSource') or {}
        if proof and not (proof.get('contextId') and proof.get('querySessionId')):
            capture = turn.service.store.get_capture(turn.service.owner, record['captureRef'])
            receipt = turn.service.sources.for_capture(capture).raw_receipt(capture['response'])
            if not receipt.get('context', {}).get('contextId') or not receipt.get('querySessionId'):
                raise AnalysisError('SOURCE_CONTEXT_UNAVAILABLE', '历史范围缺少原始查询凭据，需要重新确认该范围。')
            proof.update(contextId=receipt['context']['contextId'], querySessionId=receipt['querySessionId'])
        if explicit and (record.get('appliesToAllTargets') or explicit.keys() >= target_ids):
            uncovered = target_ids - explicit.keys()
            if not uncovered:
                continue
            item = deepcopy(old)
            item.update(targetIds=sorted(uncovered), id=record.get('conditionId') or old['id'])
            if proof.get('executionId'):
                item['confirmedSource'] = deepcopy(proof)
            scopes.append(item)
            inherited_text.extend(selector_evidence(old['selector']))
            continue
        matches = [item for item in current if concept(item.get('dimensionHint')) in aliases and
                   (not (item.get('confirmedSource') or {}).get('scopeId') or not record.get('conditionId')
                    or item['confirmedSource']['scopeId'] == record['conditionId'])
                   and (not independent or record.get('appliesToAllTargets') is not False
                        or not record.get('conditionId') or item.get('targetIds'))]
        if len(matches) > 1:
            raise AnalysisError('FOLLOWUP_DIMENSION_SCOPE_CONFLICT', '同一已确认维度不能重复声明多个范围。')
        if matches:
            if matches[0].get('selector') != old.get('selector'):
                raise AnalysisError('FOLLOWUP_DIMENSION_SCOPE_CONFLICT',
                    '使用 scopeEdits 明确修改维度范围，或提交由本轮原话支持的实际选择器。', {'dimensionHint': old['dimensionHint']})
            if record.get('confirmedSource', {}).get('executionId'):
                matches[0]['confirmedSource'] = deepcopy(record['confirmedSource'])
            # Identical selectors inherit their already confirmed wording as well.
            # A model paraphrase is not new evidence for a prior range.
            matches[0]['sourceText'] = old['sourceText']
            inherited_text.extend(selector_evidence(old['selector']))
            continue
        if not record.get('appliesToAllTargets'):
            raise AnalysisError('FOLLOWUP_DIMENSION_TARGET_REQUIRED',
                '上一轮范围只作用于部分指标，请明确它在本轮对应的目标，不能扩大到所有指标。', {'scope': old})
        item = deepcopy(old)
        if record.get('confirmedSource', {}).get('executionId'):
            item['confirmedSource'] = deepcopy(record['confirmedSource'])
        item['id'] = record.get('conditionId') or 'inherited-' + digest([key, item['selector']])[:16]
        item['targetIds'] = []
        scopes.append(item)
        inherited_text.extend(selector_evidence(item['selector']))
    if inherited_text:
        request['contextText'] = ' '.join(dict.fromkeys([request.get('contextText', ''), *inherited_text])).strip()
    return request


def selector_evidence(selector):
    """Names already confirmed for this scope; never default member codes."""
    return ([selector['rootText']] if selector.get('rootText') else []) + list(selector.get('members', []))


def check_scope_evidence(request):
    """The host validates supplied evidence; dimension/range semantics belong to the metadata service."""
    scopes = (request.get('intentDraft') or {}).get('dimensionScopes', [])
    if not scopes:
        return
    evidence = ' '.join(str(request.get(key) or '') for key in ('question', 'contextText'))
    for scope in scopes:
        source = scope.get('sourceText')
        if not isinstance(source, str) or not source.strip() or not scope.get('confirmedSource') and source not in evidence:
            raise AnalysisError('DIMENSION_SCOPE_EVIDENCE_INVALID',
                '维度范围必须引用本轮原文或宿主已确认上下文，不能编造范围要求。')


def validate_execution(request, data):
    """Compare public range intent to model bindings and the native selectors actually submitted."""
    scopes = (request.get('intentDraft') or {}).get('dimensionScopes', [])
    if not scopes:
        return
    check_scope_evidence(request)
    resolved = [item for item in data.get('scopeResolution', []) if item.get('status') == 'RESOLVED']
    if not data.get('scopeVerification', {}).get('bindingComplete'):
        raise AnalysisError('BUDGET_QUERY_SCOPE_UNVERIFIED', '维度范围没有完成模型绑定校验。')
    targets = {target['id']: target for target in data.get('targets', [])}
    origins = {origin['originId']: origin for origin in data.get('origins', [])}
    batches = {batch['batchId']: batch for step in data.get('stepResults', []) for batch in step.get('batchResults', [])}
    forms = {step['stepId']: step.get('formResults', []) for step in data.get('stepResults', [])
             if step.get('operation') == 'FORM_VIEW_QUERY' and step.get('stepId')}
    for result in data.get('resultSets', []):
        target = targets.get(result.get('targetId'), {})
        logical_id = target.get('logicalTargetId', str(target.get('id', '')).split(':', 1)[0])
        binding_key = result.get('context', {}).get('target', {}).get('formBindingKey')
        for draft in scopes:
            if draft.get('targetIds') and logical_id not in draft['targetIds']:
                continue
            bindings = [item for item in resolved if item.get('id') == draft['id']
                        and item.get('targetId') == result.get('targetId') and item.get('binding') == binding_key
                        and item.get('interpretationId', result.get('interpretationId')) == result.get('interpretationId')]
            if not bindings:
                raise AnalysisError('BUDGET_QUERY_SCOPE_UNVERIFIED', '结果集缺少所要求维度范围的绑定依据。')
            for row in result.get('rows', []):
                if row.get('valueState') not in ('PRESENT', 'NULL', 'NO_DATA'):
                    continue
                source_batches = [batches.get(origins.get(ref, {}).get('batchId')) for ref in row.get('originRefs', [])]
                source_batches = [batch for batch in source_batches if batch is not None and batch.get('disposition') == 'SUCCEEDED']
                # Origin field layout is validated by the source adapter; keep the range check independent of amount checks.
                for binding in bindings:
                    condition = binding['condition']
                    selector_key = {'ALL': 'all', 'VALUES': 'values', 'HIERARCHY': 'hierarchy', 'FILTER': 'where'}[draft['selector']['type']]
                    inclusive = selector_key == 'all' and bool(draft['selector'].get('rootText'))
                    if inclusive:
                        hierarchy = condition.get('hierarchy') or {}
                        valid = condition.get('dimCode') == 'MD_ORG' and hierarchy.get('includeSelf') is True and bool(hierarchy.get('rootCode'))
                    else:
                        valid = selector_key in condition and (selector_key != 'all' or condition['all'] is True)
                        if selector_key == 'hierarchy' and (condition.get('hierarchy') or {}).get('includeSelf'):
                            valid = False
                    if not valid:
                        raise AnalysisError('BUDGET_QUERY_SCOPE_UNVERIFIED', '模型绑定改变了用户要求的范围类型。')
                    if any(_exact_form_scope(condition, binding_key, form, row, origin)
                           for ref in row.get('originRefs', []) for origin in [origins.get(ref, {})]
                           if origin.get('sourceType') == 'FORM_RUNTIME' for form in forms.get(origin.get('stepId'), [])):
                        continue
                    if request.get('purpose') == 'PREPARE_MATERIALS':
                        proof = data.get('scopeVerification', {})
                        coordinate = {'binding': binding_key, 'targetId': result.get('targetId'),
                                      'dimensions': row.get('dimensions'), 'measureCode': row.get('measureCode'),
                                      'modelCode': str(row.get('cellExp')).split('[', 1)[0]}
                        checks = [check for check in proof.get('selectorChecks', [])
                                  if check.get('binding') == binding_key and check.get('targetId') == result.get('targetId')
                                  and check.get('id') == draft['id']
                                  and check.get('interpretationId', result.get('interpretationId')) == result.get('interpretationId')]
                        if coordinate in proof.get('analysisCoordinates', []) and any(
                                _scope_admitted(condition, actual, {'metrics': check.get('executedMetrics', []), 'diagnostics': check}, row)
                                for check in checks for actual in check.get('executedConditions', [])) and (
                                not source_batches or any(all(_row_admitted(actual, row)
                                    for actual in batch.get('request', {}).get('batchDimensions', [])) for batch in source_batches)):
                            continue
                    exact = any(_exact_scope_admitted(condition, batch, row, origins.get(ref, {}))
                                for ref in row.get('originRefs', []) for batch in source_batches
                                if batch.get('batchId') == origins.get(ref, {}).get('batchId'))
                    if not exact and not any(any(_scope_admitted(condition, actual, batch, row) for actual in batch.get('request', {}).get('batchDimensions', [])) for batch in source_batches):
                        raise AnalysisError('BUDGET_QUERY_SCOPE_UNVERIFIED',
                            '实际批量请求没有执行已声明的维度范围，不能用默认维值代替全部或下级。',
                            {'scopeId': draft['id'], 'dimCode': binding['dimCode']})


def _exact_form_scope(condition, binding, form, row, origin):
    members = condition.get('values')
    if (set(condition) != {'dimCode', 'values'} or not isinstance(members, list)
            or len(members) != 1 or form.get('disposition') != 'SUCCEEDED'):
        return False
    runtime = form.get('runtime') or {}
    source = origin.get('runtime') or {}
    context = runtime.get('context') or {}
    dim, member = condition['dimCode'], members[0]
    if (member is None or not source.get('cell') or not source.get('observationId')
            or source['observationId'] != (runtime.get('observation') or {}).get('observationId')
            or binding != (context.get('target') or {}).get('formBindingKey')
            or (row.get('dimensions') or {}).get(dim) != member):
        return False
    opening = (context.get('requestedDimensions') or {}, context.get('effectiveDimensions') or {})
    if all(values.get(dim) == member for values in opening):
        return True
    return (all(dim not in values or values[dim] == member for values in opening)
            and (source.get('cellDimensions') or {}).get(dim) == member
            and source['cell'] in ((form.get('preparation') or {}).get('targetKeys') or []))


def _exact_scope_admitted(expected, batch, row, origin):
    """Singleton intent can use exact cells; ALL/hierarchy/filter still require their native range evidence."""
    values = expected.get('values')
    if set(expected) != {'dimCode', 'values'} or not isinstance(values, list) or len(values) != 1:
        return False
    if batch.get('disposition') != 'SUCCEEDED':
        return False
    dimension, value, ref = expected['dimCode'], values[0], origin.get('targetRef')
    if not ref or row.get('dimensions', {}).get(dimension) != value:
        return False
    targets = [target for target in batch.get('request', {}).get('cellTargets', []) if target.get('targetRef') == ref]
    returned = [result for result in batch.get('data', {}).get('cellResults', []) if result.get('targetRef') == ref]
    if len(targets) != 1 or len(returned) != 1:
        return False
    target, actual = targets[0], returned[0]
    return (target.get('dimensions', {}).get(dimension) == value
            and actual.get('dimensions', {}).get(dimension) == value
            and target.get('metric') == actual.get('metric')
            and row.get('measureCode') == actual.get('measureCode')
            and all(target.get('dimensions', {}).get(key) == item and row.get('dimensions', {}).get(key) == item
                    for key, item in actual.get('dimensions', {}).items()))


def _row_admitted(condition, row):
    value = row.get('dimensions', {}).get(condition.get('dimCode'))
    return 'values' not in condition or value in condition['values']


def _preserves(expected, actual):
    if expected.get('dimCode') != actual.get('dimCode'):
        return False
    if 'values' in expected:
        return bool(actual.get('values')) and set(actual['values']) <= set(expected['values'])
    return all(actual.get(key) == value for key, value in expected.items())


def _scope_admitted(expected, actual, batch, row):
    if _subtree_matches(expected, actual, batch):
        return (_row_admitted(actual, row) or 'MD_ORG' not in row.get('dimensions', {})
                and bool((batch.get('request') or {}).get('aggregation')))
    if not _row_admitted(actual, row):
        return False
    if _preserves(expected, actual):
        return True
    # This evidence is generated by the application after runtime-grid matching, not by the model.
    for proof in batch.get('diagnostics', {}).get('scopeIntersections', []):
        if proof.get('condition') != expected or proof.get('executedCondition') != actual:
            continue
        value = proof.get('value')
        dimension = expected.get('dimCode')
        if value is None or actual.get('values') != [value] or actual.get('dimCode') != dimension:
            continue
        keys, metrics = proof.get('cellKeys', []), batch.get('metrics', [])
        if not keys or not metrics or not all(
                metric.get('selectionCellKey') in keys
                and metric.get('selectionObservationId') == proof.get('observationId')
                and metric.get('selectedDimensions', {}).get(dimension) == value for metric in metrics):
            continue
        if expected.get('all') is True:
            return value != '00000000'
        if 'values' in expected:
            return value in expected['values']
        resolution = batch.get('diagnostics', {}).get('scopeRangeResolution', {})
        if resolution.get('disposition') != 'SUCCEEDED' or not any(
                _preserves(expected, condition) or _subtree_matches(expected, condition, resolution)
                for condition in resolution.get('request', {}).get('batchDimensions', [])):
            continue
        data = resolution.get('data', {})
        columns = [column.get('name') for column in data.get('columns', [])]
        if dimension in columns and any(len(row) > columns.index(dimension)
                and row[columns.index(dimension)] == value for row in data.get('rows', [])):
            return True
    return False


def _subtree_matches(expected, actual, batch):
    hierarchy = expected.get('hierarchy') or {}
    proof = (batch.get('diagnostics') or {}).get('organizationSubtree') or {}
    return (hierarchy.get('includeSelf') is True and expected.get('dimCode') == actual.get('dimCode') == 'MD_ORG'
            and expected == proof.get('condition') and actual == proof.get('executedCondition')
            and hierarchy.get('rootCode') in actual.get('values', []))

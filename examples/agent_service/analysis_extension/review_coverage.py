"""Check review output consistency, without pretending to judge business semantics."""
from .models import AnalysisError

COVERAGE_REFERENCE_LIMIT = 12


def validate_coverage(verdict, material):
    coverage = verdict.get('coverage', [])
    if not coverage:
        raise AnalysisError('REVIEW_COVERAGE_INVALID', '审查没有返回本阶段的关键要求覆盖结论。')
    if any(item['status'] == 'MISSING' for item in coverage) and not any(
            item.get('severity') == 'BLOCKING' for item in verdict.get('issues', [])):
        raise AnalysisError('REVIEW_COVERAGE_INVALID', '审查标记关键要求遗漏，却未给出对应实质问题。')
    # Coverage is a model judgment. This check only validates referenced identities.
    known = set()
    def collect(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key.endswith(('Ref', 'Id')) and isinstance(child, str):
                    known.add(child)
                elif key.endswith(('Refs', 'Ids')) and isinstance(child, list):
                    known.update(ref for ref in child if isinstance(ref, str))
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)
    # Readable tables contain the same exact references in Markdown cells.
    from .readable_material import restore_material
    restored = restore_material(material) if material.get('materialFormat') else material
    collect(restored)
    objectives = {o['number']: o for o in restored.get('objectiveCoverage', [])}
    visible = {v['derivedId'] for v in restored.get('derived', []) if v.get('derivedId')}
    applicable = {i: set(o.get('formulaRefs', [])) & visible for i, o in objectives.items()
                  if o['capability'] == 'DATA_COMPOSITION' and not o.get('exploratory')}
    checked = set()
    covered_rows = {}
    for index, row in enumerate(coverage):
        number = row.get('objective')
        if number is None:
            # An exact cited formula can identify its sole owner. Keep the reviewer's judgment intact.
            owners = [n for n, refs in applicable.items() if refs.intersection(row.get('evidenceRefs', []))]
            if len(owners) != 1:
                continue
            number = row['objective'] = owners[0]
        if number not in objectives:
            raise AnalysisError('REVIEW_COVERAGE_INVALID', '核对对象编号必须来自本阶段材料。')
        if row['status'] == 'COVERED' and applicable.get(number):
            covered_rows.setdefault(number, []).append(index)
        checked.add(number)
    missing = [n for n, refs in applicable.items() if refs and n not in checked]
    # A reviewer may split one objective into composition, scope and display checks.
    # The objective needs its own structural evidence once. Its other checks can cite their own facts.
    formula_refs = {}
    for number, indexes in covered_rows.items():
        if any(applicable[number].intersection(coverage[i]['evidenceRefs']) for i in indexes):
            continue
        formula_refs[indexes[0]] = sorted(applicable[number])
    unknown, invalid_positions = [], {}
    for index, item in enumerate(coverage):
        refs = item['evidenceRefs']
        invalid = [pos for pos, ref in enumerate(refs) if ref not in known]
        unknown.extend(refs[pos] for pos in invalid)
        if index in formula_refs and not invalid and len(set(refs)) == COVERAGE_REFERENCE_LIMIT:
            # Make room for the required source while retaining the remaining valid citations.
            invalid.append(len(refs) - 1)
        if invalid or index in formula_refs:
            invalid_positions[index] = invalid
    if missing or invalid_positions:
        messages, details = [], {}
        if missing:
            messages.append('请补充本阶段尚未核对的数据构成目标 ' + '、'.join(map(str, missing)))
            details['missingObjectives'] = {str(n): sorted(applicable[n]) for n in missing}
        if formula_refs:
            messages.append('各构成结论需要对应目标的公式依据。')
            details['formulaRefsByIndex'] = formula_refs
        if invalid_positions:
            details['coverageIndexes'] = list(invalid_positions)
        if unknown:
            messages.append('覆盖结论的数据定位无法对应本次材料，请使用实际数据行、脚本或结果的位置。')
            details['unknownEvidenceRefs'] = list(dict.fromkeys(unknown))[:12]
        error = AnalysisError('REVIEW_COVERAGE_INVALID', ' '.join(messages), details)
        error.invalid_positions = invalid_positions
        raise error

"""交付投影不得丢失主体、未取值成员或实际执行依赖。"""
from copy import deepcopy
from unittest import TestCase

from analysis_extension.review_projection import project_analysis_review


class ReviewProjectionTests(TestCase):
    def fixture(self):
        return {'facts': [{'factId': 'present', 'value': '1'}, {'factId': 'missing', 'value': None}],
                'scope': {'members': ['a', 'b']}, 'completion': {'pendingTaskIds': ['pending']},
                'toolFailures': [{'code': 'SOURCE_FAILED'}],
                'documentBindings': {'bindings': [{'valueRef': 'shown'}]},
                'derived': [
                    {'derivedId': 'shown', 'outputKind': 'TABLE', 'executionStatus': 'COMPLETED', 'inputRefs': ['middle'], 'pythonRunRef': 'run'},
                    {'derivedId': 'middle', 'outputKind': 'TABLE', 'executionStatus': 'COMPLETED', 'inputRefs': ['present', 'missing']},
                    {'derivedId': 'unused', 'outputKind': 'TABLE', 'executionStatus': 'COMPLETED', 'pythonRunRef': 'unused-run'},
                    {'derivedId': 'failed', 'outputKind': 'TABLE', 'executionStatus': 'FAILED', 'diagnostics': ['缺数']},
                    {'derivedId': 'diagnostic', 'outputKind': 'DIAGNOSTIC', 'executionStatus': 'COMPLETED', 'data': {'value': None}}],
                'pythonRuns': [{'runRef': 'run', 'inputRefs': ['middle'], 'inputRecords': [{'ref': 'missing', 'value': None}]},
                               {'runRef': 'unused-run', 'inputRefs': []}]}

    def test_dependency_closure_preserves_population_null_and_diagnostics(self):
        original = self.fixture()
        before = deepcopy(original)
        result = project_analysis_review(original)
        self.assertEqual([item['derivedId'] for item in result['derived']], ['shown', 'middle', 'failed', 'diagnostic'])
        self.assertEqual(result['pythonRuns'], original['pythonRuns'][:1])
        for field in ('facts', 'scope', 'completion', 'toolFailures'):
            self.assertEqual(result[field], original[field])
        self.assertEqual(original, before)
        self.assertEqual(result['reviewProjection']['omittedExploratoryTableCount'], 1)

    def test_actual_python_inputs_and_work_items_are_roots(self):
        original = self.fixture()
        original['pythonRuns'][0]['inputRefs'].append('unused')
        projected = project_analysis_review(original)
        self.assertEqual(projected['reviewTargets'], ['shown'])
        self.assertEqual({key:value for key,value in projected.items() if key != 'reviewTargets'}, original)
        original['pythonRuns'][0]['inputRefs'].remove('unused')
        original['completion']['items'] = [{'ref': 'unused'}]
        projected = project_analysis_review(original)
        self.assertEqual(projected['reviewTargets'], ['shown', 'unused'])
        self.assertEqual({key: value for key, value in projected.items() if key != 'reviewTargets'}, original)

    def test_no_declared_delivery_references_does_not_guess(self):
        original = self.fixture()
        original.pop('documentBindings')
        self.assertEqual(project_analysis_review(original), original)

    def test_explicit_replacement_drops_unused_old_diagnostic_but_keeps_downstream_dependencies(self):
        original = self.fixture()
        original['derived'][-1].update(operator='PYTHON', pythonRunRef='old-run')
        original['pythonRuns'] += [{'runRef': 'old-run', 'status': 'COMPLETED'}]
        original['pythonRuns'][0].update(status='COMPLETED', supersedesRunRefs=['old-run'])
        projected = project_analysis_review(original)
        self.assertNotIn('diagnostic', [item['derivedId'] for item in projected['derived']])
        self.assertTrue(projected['reviewProjection']['supersededRuns'])
        original['derived'][0]['inputRefs'].append('diagnostic')
        projected = project_analysis_review(original)
        self.assertIn('diagnostic', [item['derivedId'] for item in projected['derived']])
        self.assertIn('old-run', [item['runRef'] for item in projected['pythonRuns']])

    def test_selected_correction_keeps_frozen_inputs_and_excludes_replaced_result(self):
        original = self.fixture()
        original['derived'].extend([
            {'derivedId': 'old_amount', 'operator': 'PYTHON', 'pythonRunRef': 'old',
             'outputKind': 'SCALAR', 'value': '60', 'inputRefs': ['present']},
            {'derivedId': 'recomputed', 'operator': 'PYTHON', 'pythonRunRef': 'new',
             'outputKind': 'SCALAR', 'value': '30', 'inputRefs': ['present']}])
        original['pythonRuns'].extend([
            {'runRef': 'old', 'status': 'COMPLETED', 'inputRefs': ['present']},
            {'runRef': 'new', 'status': 'COMPLETED', 'supersedesRunRefs': ['old'],
             'inputRefs': ['present', 'old_amount'], 'inputRecords': [{'ref': 'old_amount', 'value': '60'}]}])
        original['answerOutputRefs'] = ['recomputed', 'output_of_other_analysis']
        result = project_analysis_review(original)
        self.assertEqual(result['reviewTargets'], ['recomputed', 'shown'])
        self.assertNotIn('old_amount', [v['derivedId'] for v in result['derived']])
        self.assertEqual(result['pythonRuns'][-2:], original['pythonRuns'][-2:])
        from analysis_extension.review_request import make_review_request
        markdown = make_review_request(result).markdown
        self.assertIn('已明确替代', markdown)
        self.assertIn('60', markdown)
        self.assertIn('30', markdown)

        for reason in ('delivery', 'delivered_run', 'computed', 'failed', 'unverified_input'):
            with self.subTest(reason=reason):
                material = deepcopy(original)
                if reason == 'delivery':
                    material['documentBindings']['bindings'].append({'valueRef': 'old_amount'})
                elif reason == 'delivered_run':
                    material['claims'] = [{'pythonRunRef': 'old'}]
                elif reason == 'computed':
                    material['derived'][-1]['inputRefs'].append('old_amount')
                elif reason == 'failed':
                    material['pythonRuns'][-1]['status'] = 'FAILED'
                else:
                    material['pythonRuns'][-1]['inputRecords'] = []
                retained = project_analysis_review(material)
                self.assertIn('old_amount', [v['derivedId'] for v in retained['derived']])

    def test_unbound_document_preserves_independent_results_after_a_replacement(self):
        original = self.fixture()
        original.pop('documentBindings')
        original['derived'][-1].update(operator='PYTHON', pythonRunRef='old')
        original['pythonRuns'].append({'runRef': 'old', 'status': 'COMPLETED'})
        original['pythonRuns'][0].update(status='COMPLETED', supersedesRunRefs=['old'])
        result = project_analysis_review(original)
        self.assertEqual([v['derivedId'] for v in result['derived']], ['shown', 'middle', 'unused', 'failed'])
        self.assertNotIn('reviewTargets', result)

    def test_document_remembers_its_own_result_selection_for_later_reviews(self):
        from analysis_extension.plan_revisions import delivery_calculation_status
        from analysis_extension.query_result_evidence import report_answer_outputs
        values = [{'derivedId': 'd1', 'pythonRunRef': 'p1', 'calculationValidation': 'PASS'},
                  {'derivedId': 'd2', 'pythonRunRef': 'p2', 'calculationValidation': 'BLOCKED'}]
        artifact = {'freeDocument': {'valueRefs': []}, 'derivedValues': values}
        selected = [{'pythonRunRef': 'p1', 'outputRefs': ['d1', 'd2', 'other', 'd1']}]
        self.assertEqual(report_answer_outputs(artifact, selected), ['d1'])
        artifact['freeDocument']['answerOutputRefs'] = ['d1']
        self.assertEqual(report_answer_outputs(artifact, []), ['d1'])
        self.assertEqual(delivery_calculation_status(artifact), 'PASS')
        artifact['freeDocument']['answerOutputRefs'] = ['d2']
        self.assertEqual(delivery_calculation_status(artifact), 'BLOCKED')

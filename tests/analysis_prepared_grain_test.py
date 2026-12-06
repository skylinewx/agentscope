from unittest import TestCase

from analysis_business_query_test import business_fixture, update
from analysis_extension.models import AnalysisError
from analysis_extension.prepared_inputs import _confirmed_grain


class ConfirmedPreparedGrainTest(TestCase):
    def test_reopened_facts_can_use_catalog_of_their_original_selection(self):
        from copy import deepcopy
        from analysis_extension.prepared_inputs import _selection_catalog
        capture, form, context, origin = self.fixture('EXPENSE', '费用类别')
        # Keep the ordinary query receipt for its native form coordinates.
        cell_receipt = deepcopy(origin)
        cell_receipt['data']['dimensionCatalog'] = []
        update(capture, cell_receipt)
        binding = context['target']['formBindingKey']
        origin['data']['resultSets'] = [{'context':context, 'resultSetId':'costs','rows':[{'factId':'cost'}]}]
        origin['context'].update(sourceId='ledger', snapshotId='v1')
        observed = deepcopy(origin)
        observed['data'].update(dimensionCatalog=[], resolution={'sourceSelection':{
            'executionId':'original','resultSetId':'costs','factIds':['cost']}})
        originals = {'original':[(capture,origin)]}
        labels = _selection_catalog(originals,capture,observed,binding)
        self.assertEqual(_confirmed_grain(capture,form,context,['费用类别'],labels), ['EXPENSE'])
        for change in ('snapshot','binding','fact','execution','resultSet'):
            with self.subTest(change=change):
                request, key = deepcopy(observed), binding
                selected = request['data']['resolution']['sourceSelection']
                if change=='snapshot': request['context']['snapshotId']='v2'
                elif change=='binding': key='other'
                elif change=='fact': selected['factIds']=['different']
                elif change=='execution': selected['executionId']='different'
                else: selected['resultSetId']='different'
                self.assertFalse(_selection_catalog(originals,capture,request,key))

    def fixture(self, dimension='MD_ORG', label='组织机构'):
        context = {'target': {'formBindingKey': 'BUDTASK/T|BUDVIEW/V'},
                   'effectiveDimensions': {dimension: 'object-1', 'SCENE': 'BUDGET'}}
        form = {'preparation': {'targetKeys': ['3:5']},
                'cells': [{'key': '3:5', 'modelCode': 'MODEL_N', 'dimensions': {'ACCOUNT': 'profit'}}]}
        data = {'dimensionCatalog': [{'dimCode': dimension, 'modelCode': 'MODEL', 'label': label, 'names': [label]}],
                'scopeResolution': [{'dimCode': dimension, 'binding': 'BUDTASK/T|BUDVIEW/V', 'status': 'RESOLVED',
                                     'condition': {'dimCode': dimension, 'hierarchy': {'rootCode': 'root', 'level': 2}}},
                                    {'dimCode': 'SCENE', 'binding': 'BUDTASK/T|BUDVIEW/V', 'status': 'RESOLVED',
                                     'condition': {'dimCode': 'SCENE', 'values': ['BUDGET']}}]}
        capture, receipt = business_fixture()
        receipt['data'].update(data)
        update(capture, receipt)
        return capture, form, context, receipt

    def test_actual_catalog_resolves_names_for_any_dimension(self):
        for code, label in [('MD_ORG', '组织机构'), ('MD_DEPT', '部门'), ('MD_PROJECT', '项目')]:
            capture, form, context, _ = self.fixture(code, label)
            self.assertEqual(_confirmed_grain(capture, form, context, [label]), [code])
            self.assertEqual(_confirmed_grain(capture, form, context, [code]), [code])

    def test_confirmed_range_is_grain_even_when_only_one_filtered_member_remains(self):
        capture, form, context, _ = self.fixture()
        self.assertEqual(_confirmed_grain(capture, form, context), ['MD_ORG'])

    def test_fixed_values_and_other_form_ranges_do_not_become_subject_grain(self):
        capture, form, context, receipt = self.fixture()
        receipt['data']['scopeResolution'][0]['binding'] = 'BUDTASK/T|BUDVIEW/OTHER'
        update(capture, receipt)
        self.assertIsNone(_confirmed_grain(capture, form, context))

    def test_ambiguous_or_unavailable_name_is_not_silently_mapped(self):
        capture, form, context, receipt = self.fixture()
        context['effectiveDimensions']['OTHER_ORG'] = 'other'
        receipt['data']['dimensionCatalog'].append({'dimCode': 'OTHER_ORG', 'modelCode': 'MODEL', 'label': '组织机构'})
        update(capture, receipt)
        for names in (['组织机构'], ['不存在'], ['MD_ORG', 'MD_ORG']):
            with self.assertRaises(AnalysisError):
                _confirmed_grain(capture, form, context, names)
        self.assertEqual(_confirmed_grain(capture, form, context, ['MD_ORG']), ['MD_ORG'])

    def test_same_label_in_unrelated_model_does_not_make_current_name_ambiguous(self):
        capture, form, context, receipt = self.fixture()
        context['effectiveDimensions']['OTHER_ORG'] = 'other'
        receipt['data']['dimensionCatalog'].append({'dimCode': 'OTHER_ORG', 'modelCode': 'OTHER_MODEL', 'label': '组织机构'})
        update(capture, receipt)
        self.assertEqual(_confirmed_grain(capture, form, context, ['组织机构']), ['MD_ORG'])

    def test_model_prefix_is_not_a_model_binding(self):
        capture, form, context, receipt = self.fixture()
        form['cells'][0]['modelCode'] = 'MODEL_DETAIL_N'
        receipt['data']['dimensionCatalog'][0]['modelCode'] = 'MODEL_DETAIL'
        context['effectiveDimensions']['OTHER_ORG'] = 'other'
        receipt['data']['dimensionCatalog'].append({'dimCode': 'OTHER_ORG', 'modelCode': 'MODEL', 'label': '组织机构'})
        update(capture, receipt)
        self.assertEqual(_confirmed_grain(capture, form, context, ['组织机构']), ['MD_ORG'])

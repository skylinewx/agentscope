"""Adapt a captured ontology batch result. The MCP plan and envelope are test fixtures."""
import json
from pathlib import Path
from unittest import TestCase

import analysis_fixtures  # Sets up the local analysis extension for standalone discovery.
from analysis_extension.adapters.budget_v2 import adapt
from analysis_extension.models import AnalysisError


class OntologyBatchReceiptTest(TestCase):
    def setUp(self):
        fixture = Path(__file__).parent / 'fixtures/budget-regression/ontology-sorted-batch.json'
        sample = json.loads(fixture.read_text(encoding='utf-8'))
        self.request = sample['request']
        self.receipt = sample['receipt']
        self.batch = self.receipt['data']['stepResults'][0]['batchResults'][0]

    def adapt_receipt(self):
        capture = {
            'captureRef': 'batch-ref', 'captureState': 'success', 'resourceId': 'test-source',
            'originalToolName': 'execute_semantic_plan', 'sourceAdapter': {'id': 'budget-v2', 'version': '1'},
            'request': self.request,
            'response': {'content': [{'type': 'text', 'text': json.dumps(self.receipt, ensure_ascii=False)}]},
        }
        selection = {'captureRef': 'batch-ref', 'stepId': 'batch', 'batchId': self.batch['batchId'],
                     'columnNames': ['metric1', 'metric2']}
        scope = {'label': '合成单位全范围', 'selectionReason': '预算查询范围',
                 'memberDimension': 'MD_ORG', 'members': ['A', 'B', 'C', 'D', 'E']}
        return adapt({'batch-ref': capture}, [selection], scope, 100)

    def test_sorted_accounts_preserve_zero_and_successful_null(self):
        result = self.adapt_receipt()
        facts = result['facts']
        self.assertEqual(len(facts), 10)
        profit = [fact for fact in facts if fact['measureCode'] == 'metric1']
        self.assertEqual([fact['objectId'] for fact in profit], ['A', 'B', 'C', 'E', 'D'])
        self.assertEqual([fact['value'] for fact in profit], ['30000.00', '20000.00', '10000.00', '0', None])
        self.assertEqual([fact['valueState'] for fact in profit], ['PRESENT'] * 4 + ['NO_VALUE'])
        self.assertEqual({(fact['measureCode'], fact['dimensions']['ACCOUNT']) for fact in facts},
                         {('metric1', 'PROFIT'), ('metric2', 'COST')})
        self.assertEqual(result['scope']['coverage'], 'COMPLETE')

    def test_receipt_with_a_different_source_expression_is_rejected(self):
        self.batch['request']['metrics'][0]['cellExp'] = 'M_N[Z,ACCOUNT="OTHER"]'
        with self.assertRaises(AnalysisError) as error:
            self.adapt_receipt()
        self.assertEqual(error.exception.code, 'REQUEST_MISMATCH')

from analysis_contract_test_helpers import visible_markup
"""Document publication must preserve values, preview identity and isolation."""
import json
from copy import deepcopy
from html.parser import HTMLParser

from analysis_fixtures import OWNER, saved_fixture
from analysis_presentation_fixtures import PresentationCase
from analysis_extension.free_document import compile_document, freeze_source
from analysis_extension.models import AnalysisError
from analysis_extension.tools import AnalysisPublish


class FreeDocumentTests(PresentationCase):
    async def test_signed_difference_binding_in_prose_keeps_its_direction(self):
        await self.request()
        artifact = self.store.get_analysis(OWNER, self.ref)
        fact = next(f for f in artifact['facts'] if f['factId'] == self.fact)
        fact['value'] = '-74.20'
        doc = {'title': '支出比较', 'bindings': [{'key':'difference', 'valueRef':self.fact}]}
        for source in ({'markdown':'实际比预算少支出 **{{difference}}** 元。'},
                       {'markdown':'本月实际比预算少 **{{difference}} 元**。'},
                       {'markdown':'本月收入较上月多了 **{{difference}}** 元。'},
                       {'html':'<html><head></head><body><p>本月较上月多支付 <em>{{difference}}</em> 元。</p></body></html>'}):
            with self.subTest(source=source), self.assertRaises(AnalysisError) as caught:
                compile_document(artifact, {**doc, **source})
            self.assertEqual('REPORT_DIFFERENCE_DIRECTION', caught.exception.code)
            self.assertEqual('difference', caught.exception.details['bindingKey'])
        for wording in ('实际减预算为 **{{difference}}** 元。', '阈值低于 {{difference}} 元。'):
            self.assertIn('-74.20', compile_document(artifact, {**doc, 'markdown':wording})['html'])
        fact['value'] = '74.20'
        self.assertIn('74.20', compile_document(artifact, {**doc, 'markdown':'实际比预算少支出 {{difference}} 元。'})['html'])

    async def test_source_qualifier_uses_the_actual_display_name_for_the_selected_stage(self):
        await self.request()
        artifact = self.store.get_analysis(OWNER, self.ref)
        for fact in artifact['facts']:
            fact['dimensions']['MD_STAGE'] = 'END'
            fact.setdefault('dimensionNames', {})['MD_STAGE'] = '执行版'
        markdown = '| 金额出处 |\n|---|\n| 年度任务；阶段审定版 |'
        doc = {'title':'来源', 'markdown':markdown}
        with self.assertRaises(AnalysisError) as caught:
            compile_document(artifact, doc)
        self.assertEqual(caught.exception.code, 'REPORT_SOURCE_COORDINATE_CONFLICT')
        self.assertEqual(caught.exception.details['sourceLabel'], '执行版')
        with self.assertRaises(AnalysisError):
            compile_document(artifact, {**doc,'markdown':markdown.replace('阶段审定版','阶段预执行版')})
        for text in ('年度任务；阶段执行版','阶段＝END','阶段是执行版'):
            compiled = compile_document(artifact, {**doc,'markdown':markdown.replace('年度任务；阶段审定版',text)})
            self.assertIn(text, compiled['markdown'])
        suggested = markdown.replace('金额出处', '后续建议')
        self.assertIn('阶段审定版', compile_document(artifact, {**doc, 'markdown':suggested})['markdown'])
        artifact['facts'][0]['dimensions']['MD_STAGE'] = 'NEXT'
        artifact['facts'][0]['dimensionNames']['MD_STAGE'] = '审定版'
        self.assertIn('阶段审定版', compile_document(artifact, doc)['markdown'])

    async def test_existing_table_cell_can_supply_a_numeric_slot(self):
        req = await self.request()
        artifact = self.store.get_analysis(OWNER, self.ref)
        value = {'derivedId': 'saved-table', 'operator': 'PYTHON', 'calculationValidation': 'PASS',
                 'outputKind': 'TABLE', 'columns': [{'name': 'balance', 'label': '余额', 'type': 'DECIMAL_STRING', 'unit': '元'}],
                 'rows': [{'rowRef': 'selected-row', 'values': {'balance': '35.01'}}]}
        artifact['derivedValues'].append(value)
        bind = {'key': 'amount', 'valueRef': 'saved-table', 'rowRef': 'selected-row', 'column': 'balance'}
        req['document']['bindings'] = [bind]
        self.assertIn('35.01', compile_document(artifact, req['document'])['html'])
        for diff in ({'column': '余额'}, {'rowRef': 'unknown'}, {'field': 'value'}):
            req['document']['bindings'] = [{**bind, **diff}]
            with self.assertRaises(AnalysisError):
                compile_document(artifact, req['document'])

    async def request(self):
        cap, selections, scope = saved_fixture(self.store, ('1234567890.123456', '-7', '0'), unit='')
        built = await self.service.build([cap], selections, scope, [], 'build-free')
        self.ref = built['analysisRef']
        artifact = self.store.get_analysis(OWNER, self.ref)
        self.fact = artifact['facts'][0]['factId']
        return {'analysisRef': self.ref, 'requestKey': 'preview-free',
                'document': {'title': '自由布局', 'html': '<!doctype html><html><head><meta charset="utf-8"><style>p{color:teal}</style></head><body><h1>比较</h1><p>{{amount}}</p><details><summary>展开</summary><p>内容</p></details><script>document.body.dataset.value=window.analysisData.amount.value;</script></body></html>',
                             'bindings': [{'key':'amount','valueRef':self.fact,'format':{'grouping':True,'decimalPlaces':2}}]}}

    async def test_preview_publish_reload_and_report_share_frozen_content(self):
        req = await self.request()
        req['renderCheckUnavailableReason'] = '离线冻结与导出契约测试未启动浏览器，实际视觉效果未验证。'
        original = self.store.get_analysis(OWNER, self.ref)
        self.delivery.root.mkdir(parents=True, exist_ok=True)
        source = self.delivery.root/'draft.html'
        source.write_text(req['document'].pop('html'),'utf-8')
        req['document']['path']='./draft.html'
        preview = await self.service.publish(**req, previewOnly=True)
        self.assertFalse(preview['diagnostics']['visualInspectionPerformed'])
        self.assertEqual(self.store.get_analysis(OWNER,self.ref),original)
        frozen = self.store.get_publication_proposal(OWNER,preview['repairRef'])
        self.assertNotIn('path',frozen['document'])
        source.write_text('<html>changed after preview</html>','utf-8')
        result = await self.service.publish(self.ref,requestKey='publish-free',repairRef=preview['repairRef'],repairs=[])
        self.assertTrue(result['delivery']['registered'])
        view=self.delivery.view(result['delivery']['path'])
        doc=view['freeDocument']
        self.assertIn('1,234,567,890.12',visible_markup(doc['html']))
        self.assertIn('1234567890.123456',visible_markup(doc['html']))
        self.assertNotIn('changed after preview',visible_markup(doc['html']))
        self.assertNotIn('未注明',visible_markup(doc['html']))
        saved=self.store.get_analysis(OWNER,self.ref)
        self.assertEqual(saved['facts'],original['facts'])
        self.assertEqual(saved['derivedValues'],original['derivedValues'])
        export=self.delivery.render_report(self.ref,'report-free')
        rendered=self.delivery.report(self.ref,export['exportRef'])['html']
        class Frames(HTMLParser):
            def handle_starttag(self,tag,attrs):
                if tag=='iframe':self.frame=dict(attrs)
        parsed=Frames();parsed.feed(rendered)
        self.assertEqual(parsed.frame['srcdoc'],doc['html'])
        self.assertEqual(parsed.frame['sandbox'],'allow-scripts')
        self.assertEqual(self.delivery.render_report(self.ref,'report-free'),export)
        self.assertEqual(self.delivery.restore(result['delivery']['path'])['freeDocument'],doc)
        self.assertEqual(self.delivery.view(result['delivery']['path'])['freeDocument'],doc)
        with self.assertRaises(AnalysisError):self.delivery.project_view(self.ref,{'filter':'negative'})
        with self.assertRaises(AnalysisError):self.delivery.render_report(self.ref,'table-free',layout='table')

    async def test_static_markdown_uses_source_facts_and_unbound_html_is_rejected(self):
        req = await self.request()
        artifact = self.store.get_analysis(OWNER, self.ref)
        doc = compile_document(artifact, {'title': '范围说明', 'markdown': '详见来源明细。'})
        self.assertEqual((doc['bindingCount'], doc['datasetCount']), (0, 0))
        self.assertEqual(set(doc['valueRefs']), {fact['factId'] for fact in artifact['facts']})
        with self.assertRaises(AnalysisError) as caught:
            compile_document(artifact, {'title': '范围说明', 'html': '<html><head></head><body>详见来源明细。</body></html>'})
        self.assertEqual(caught.exception.code, 'INVALID_DOCUMENT')

    async def test_bad_reference_is_located_repairable_and_does_not_publish(self):
        req=await self.request();req['document']['bindings'][0]['valueRef']='fact_not_current'
        response=await AnalysisPublish(self.service).call(**req,previewOnly=True)
        error=json.loads(response.content[0].text)['error']
        self.assertEqual(error['details']['path'],'/document/bindings/0/valueRef')
        self.assertEqual(self.store.get_analysis(OWNER,self.ref)['publicationState'],'DRAFT')
        fixed=await self.service.publish(self.ref,requestKey='repair-free',repairRef=error['details']['repairRef'],previewOnly=True,
            repairs=[{'op':'replace','path':'/document/bindings/0/valueRef','value':self.fact}])
        self.assertTrue(fixed['previewOnly'])
        self.assertEqual(fixed['summary']['document']['bindingCount'],1)

    async def test_fresh_document_accepts_misplaced_binding_and_dataset_arrays(self):
        cap, selectors, scope = saved_fixture(self.store)
        built = await self.service.build([cap], selectors, scope, [{'id': 'order', 'operator': 'SORT'}], 'build-arrays')
        ref = built['analysisRef']
        fact = self.store.get_analysis(OWNER, ref)['facts'][0]['factId']
        document = {'title': '来源值', 'html': '<html><head></head><body><p>{{original}} {{extra}}</p></body></html>',
                    'bindings': [{'key': 'original', 'valueRef': fact}]}
        extra_binding = {'key': 'extra', 'valueRef': fact}
        dataset = {'key': 'order', 'valueRef': 'derived_order'}
        response = await AnalysisPublish(self.service).call(analysisRef=ref, requestKey='preview-arrays',
            document=document, bindings=[extra_binding], datasets=[dataset], previewOnly=True)
        preview = json.loads(response.content[0].text)
        self.assertTrue(preview['previewOnly'])
        saved = self.store.get_publication_proposal(OWNER, preview['repairRef'])
        self.assertEqual(saved['document']['bindings'], [*document['bindings'], extra_binding])
        self.assertEqual(saved['document']['datasets'], [dataset])
        self.assertEqual(len(document['bindings']), 1)
        self.assertNotIn('datasets', document)
        self.assertEqual(self.store.get_analysis(OWNER, ref)['publicationState'], 'DRAFT')

    async def test_misplaced_bindings_still_require_valid_source_references(self):
        req = await self.request()
        bindings = req['document'].pop('bindings')
        bindings[0]['valueRef'] = 'fact_not_current'
        response = await AnalysisPublish(self.service).call(**req, bindings=bindings, previewOnly=True)
        error = json.loads(response.content[0].text)['error']
        self.assertEqual(error['details']['path'], '/document/bindings/0/valueRef')
        self.assertEqual(self.store.get_analysis(OWNER, self.ref)['publicationState'], 'DRAFT')

    async def test_missing_markdown_binding_is_repaired_in_the_saved_draft(self):
        req = await self.request()
        document = {'title': '执行情况', 'markdown': '本期差额 **{{missing}}** 元。'}
        tool = AnalysisPublish(self.service)
        first = await tool.call(**{**req, 'document': document}, previewOnly=True)
        details = json.loads(first.content[0].text)['error']['details']
        self.assertEqual((details['path'], details['unknownKeys']), ('/document/markdown', ['missing']))
        self.assertEqual(details['repairFields']['bindings'],
                         {'path': '/document/bindings', 'op': 'add', 'exists': False})
        text = {'op': 'replaceText', 'path': details['path'],
                'value': {'oldText': '**{{missing}}**', 'newText': '**{{amount}}**'}}
        for ref in ('fact_not_current', self.fact):
            response = await tool.call(analysisRef=self.ref, requestKey='repair-' + ref, repairRef=details['repairRef'],
                previewOnly=True, repairs=[text, {'op': 'replace', 'path': '/document/bindings',
                                                   'value': [{'key': 'amount', 'valueRef': ref}]}])
            result = json.loads(response.content[0].text)
            if ref == self.fact:
                self.assertTrue(result['previewOnly'])
                self.assertEqual(result['summary']['document']['bindingCount'], 1)
            else:
                self.assertEqual(result['error']['code'], 'INVALID_VALUE_REF')
                self.assertEqual(result['error']['details']['path'], '/document/bindings/0/valueRef')

    async def test_rejected_declaration_can_be_replaced_in_the_same_markdown_edit(self):
        req = await self.request()
        tool = AnalysisPublish(self.service)
        response = await tool.call(**{**req, 'document': {'title': '费用执行', 'markdown': '结余 {{unsigned}} 元。'}},
            bindings=[{'key': 'unsigned', 'valueRef': self.fact, 'unexpectedFormat': None}], previewOnly=True)
        error = json.loads(response.content[0].text)['error']
        self.assertEqual(error['code'], 'INVALID_PUBLICATION')
        details = error['details']
        self.assertEqual(details['issues'][0]['unknownFields'], ['unexpectedFormat'])
        self.assertEqual(details['repairFields']['bindings']['op'], 'replace')
        response = await tool.call(analysisRef=self.ref, requestKey='repair-declaration', repairRef=details['repairRef'],
            previewOnly=True, repairs=[
                {'op': 'replaceText', 'path': '/document/markdown',
                 'value': {'oldText': '结余 {{unsigned}} 元。', 'newText': '实际减预算为 {{signed}} 元。'}},
                {'op': 'replace', 'path': '/document/bindings', 'value': [{'key': 'signed', 'valueRef': self.fact}]}])
        preview = json.loads(response.content[0].text)
        self.assertEqual(preview['summary']['document']['bindingCount'], 1)

    async def test_external_resources_bad_paths_and_unknown_slots_rejected(self):
        req=await self.request();artifact=self.store.get_analysis(OWNER,self.ref)
        for body in ('<script src="https://example.com/a.js"></script>','<iframe src="/secret"></iframe>',
                     '<img src="https://example.com/i">','<meta http-equiv="refresh" content="0;url=/">',
                     '<base href="/">','<a href="javascript:alert(1)">link</a>','{{missing}}',
                     '<script>const value="{{amount}}";</script>','<!-- {{amount}} -->','<div title="{{amount}}"></div>'):
            doc=deepcopy(req['document']);doc['html']=f'<html><head></head><body>{body}</body></html>'
            with self.subTest(body=body),self.assertRaises(AnalysisError):compile_document(artifact,doc)
        for path in ('../else.html','C:/else.html','/else.html','a\\b.html','./a/../b.html'):
            with self.subTest(path=path),self.assertRaises(AnalysisError):freeze_source({'path':path},self.delivery.root)

    async def test_binding_injection_escapes_labels_and_keeps_missing_units_empty(self):
        req=await self.request();artifact=self.store.get_analysis(OWNER,self.ref)
        artifact['facts'][0]['objectLabel']='</script><script>bad()</script>{{notASlot}}'
        doc=compile_document(artifact,req['document'])
        self.assertNotIn('</script><script>bad()',visible_markup(doc['html']))
        self.assertIn('\\u003c/script>',visible_markup(doc['html']))
        req['document']['bindings'].append({'key':'unit','valueRef':self.fact,'field':'unit'})
        req['document']['html']=req['document']['html'].replace('{{amount}}','{{amount}}{{unit}}')
        doc=compile_document(artifact,req['document'])
        self.assertIn('<p>1,234,567,890.12</p>',visible_markup(doc['html']))

    async def test_dynamic_data_declaration_is_not_claimed_as_visible_topic_coverage(self):
        req=await self.request();artifact=self.store.get_analysis(OWNER,self.ref)
        from analysis_extension.coverage import represented
        artifact['scope']['reportTopics']=[{'title':'主题','question':'问题','factRefs':[self.fact]}]
        artifact['freeDocument']=compile_document(artifact,req['document'])
        self.assertTrue(represented(artifact)['topics'][0]['represented'])
        req['document']['html']=req['document']['html'].replace('{{amount}}','图表')
        artifact['freeDocument']=compile_document(artifact,req['document'])
        artifact['claims']=[{'parts':[{'valueRef':self.fact}]}]
        self.assertFalse(represented(artifact)['topics'][0]['represented'])

    async def test_scalar_binding_fields_scope_and_limits(self):
        req=await self.request();artifact=self.store.get_analysis(OWNER,self.ref)
        for binding in ({'key':'amount','valueRef':self.fact,'field':'localValue'},
                        {'key':'amount','valueRef':self.fact,'format':{'decimalPlaces':99}},
                        {'key':'amount','valueRef':self.fact,'amount':'99'}):
            with self.subTest(binding=binding),self.assertRaises(AnalysisError):
                compile_document(artifact,{**req['document'],'bindings':[binding]})
        with self.assertRaises(AnalysisError) as caught:
            compile_document(artifact,{**req['document'],'html':'x'*(512*1024+1)})
        self.assertEqual(caught.exception.code,'DOCUMENT_TOO_LARGE')

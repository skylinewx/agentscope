import os
from unittest import IsolatedAsyncioTestCase, skipUnless

from analysis_extension.document_checks import evaluate, require_publication_checks
from analysis_extension.free_document import compile_document
from analysis_extension.local_render import LocalRenderChecker
from analysis_extension.report_markdown import catalog


def comparison_report(cases):
    facts, sorts, figures = [], [], []
    for name, values, _ in cases:
        ordered, unavailable = [], []
        for i, value in enumerate(values):
            ref = f'{name}-{i}'
            facts.append({'factId': ref, 'objectLabel': f'项目{i}', 'unit': '元', 'value': value,
                          'valueState': 'NO_DATA' if value is None else 'PRESENT', 'dimensions': {}})
            (unavailable if value is None else ordered).append(ref)
        sorts.append({'derivedId': name, 'operator': 'SORT', 'calculationValidation': 'PASS',
                      'orderedFactIds': ordered, 'unavailableFactIds': unavailable})
        figures.append(f'![项目金额](charts/{name}.svg)')
    return compile_document({'facts': facts, 'derivedValues': sorts},
                            {'title': '项目金额比较', 'markdown': '\n\n'.join(figures)})


def variance_report():
    facts = []
    for i, actual in enumerate([str(i) for i in range(10)] + ['10.01']):
        for scene, value in [('BUDGET', '10'), ('ACTUAL', actual)]:
            facts.append({'factId': f'{i}-{scene}', 'bindingRef': 'statement', 'sourceContextId': 'snapshot',
                          'modelCode': 'finance', 'measureCode': 'amount', 'unit': '元', 'scale': '1',
                          'period': '2026', 'dimensions': {'MD_SCENE': scene, 'account': str(i)},
                          'dimensionNames': {'account': f'项目{i}'}, 'valueState': 'PRESENT', 'value': value})
    artifact = {'facts': facts, 'derivedValues': []}
    figure, = catalog(artifact, {})
    return compile_document(artifact, {'title': '项目执行', 'markdown': f'![各项差异]({figure})'})


@skipUnless(os.environ.get('RUN_ANALYSIS_BROWSER_TESTS') == '1', 'explicit real browser regression')
class ComparisonChartTests(IsolatedAsyncioTestCase):
    async def test_empty_ranking_has_a_measured_empty_result_at_publication(self):
        report = comparison_report([('empty', [None], [])])
        checker = LocalRenderChecker(channel=os.environ.get('ANALYSIS_TEST_BROWSER_CHANNEL') or None)
        records = [evaluate(report, sample) for sample in await checker.check(report)]
        require_publication_checks(report, records)
        for record in records:
            order, = record['orders']
            self.assertEqual((order['status'], order['observedCount'], order['totalCount']), ('PASS', 0, 0))
            self.assertEqual(record['numericChecks']['linearBars']['declared'], 0)

    async def test_origins_lengths_and_labels_at_both_widths(self):
        from playwright.async_api import async_playwright

        # Expected pairs give (left edge, length) as fractions of the full plot width.
        cases = [
            ('positive', ['80', '20', '0', None], [(0, 1), (0, .25), (0, 0)]),
            ('negative', ['0', '-20', '-80'], [(0, 0), (0, .25), (0, 1)]),
            ('positivePeak', ['80', '20', '0', '-20'], [(.2, .8), (.2, .2), (.2, 0), (0, .2)]),
            ('negativePeak', ['20', '-20', '-80'], [(.8, .2), (.6, .2), (0, .8)]),
            ('zero', ['0', '0'], [(0, 0), (0, 0)]),
            ('empty', [None], []),
        ]
        reports = [(comparison_report(cases), cases),
                   (variance_report(), [('visibleDifferences', [str(-n) for n in range(10, 0, -1)],
                                         [(0, n / 10) for n in range(10, 0, -1)])])]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel=os.environ.get('ANALYSIS_TEST_BROWSER_CHANNEL') or None)
            try:
                for report, expected in reports:
                    page = await browser.new_page()
                    await page.set_content(report['html'])
                    for width in (900, 420):
                        await page.set_viewport_size({'width': width, 'height': 800})
                        await page.evaluate('() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')
                        charts = await page.locator('[data-markdown-comparison]').evaluate_all('''plots => plots.map(plot =>
                            Array.from(plot.querySelectorAll('[data-analysis-bar-ref]'), bar => {
                                const track = bar.parentElement.getBoundingClientRect(), box = bar.getBoundingClientRect();
                                const label = bar.parentElement.nextElementSibling.textContent;
                                return [box.left - track.left, box.width, track.width, label];
                            }))''')
                        self.assertEqual(len(charts), len(expected))
                        for (name, values, positions), bars in zip(expected, charts):
                            with self.subTest(figure=name, width=width):
                                self.assertEqual(len(bars), len(positions))
                                for (left, length, track, label), (start, size), value in zip(bars, positions, values):
                                    self.assertGreater(track, 0)
                                    self.assertAlmostEqual(left, track * start, delta=1)
                                    self.assertAlmostEqual(length, track * size, delta=1)
                                    self.assertEqual(float(label), float(value))
                        self.assertEqual(await page.get_by_text('负值按绝对值从左向右绘制。', exact=True).count(), 1)
                    if expected is cases:
                        self.assertGreater(await page.get_by_role('cell', name='无数据', exact=True).count(), 0)
                    else:
                        self.assertIn('+0.01', await page.locator('details.source-data').first.text_content())
                        self.assertIn('负值低于预算', await page.locator('body').inner_text())
                    await page.close()
            finally:
                await browser.close()

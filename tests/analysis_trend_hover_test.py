"""Hover a period between lines in the same HTML report a reader opens."""
import os
from unittest import IsolatedAsyncioTestCase, skipUnless

from analysis_period_trends_test import artifact, document, observation
from analysis_extension.period_trends import trend_catalog


@skipUnless(os.environ.get('RUN_ANALYSIS_BROWSER_TESTS') == '1', 'explicit real browser regression')
class TrendHoverTests(IsolatedAsyncioTestCase):
    async def test_period_tooltip_shows_all_series_on_wide_and_narrow_reports(self):
        from playwright.async_api import async_playwright
        periods = [f'2026J{n:04}' for n in range(1,5)]
        series = [('平台渠道', ['20.63','25.14','22.68','20.44']),
                  ('经销商渠道', ['23.64','18.08','17.48',None]),
                  ('自营渠道', ['-3.63','19.37','23.45','0'])]
        facts = [observation(p,v,label,headers=['毛利率'],unit='%')
                 for label, values in series for p,v in zip(periods,values)]
        # One series has a confirmed empty cell; another series has no point for this period.
        facts = [r for r in facts if r['factId'] != '平台渠道'+periods[3]]
        source = artifact(*facts)
        ref, = trend_catalog(source)
        report = document(source, ref)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(channel=os.environ.get('ANALYSIS_TEST_BROWSER_CHANNEL') or None)
            try:
                page = await browser.new_page()
                await page.set_content(report['html'])
                region = page.locator('[data-analysis-trend] [role=group]')
                tooltip = region.get_by_role('tooltip',include_hidden=True)
                for width in (900,420):
                    await page.set_viewport_size({'width':width,'height':750})
                    await region.scroll_into_view_if_needed()
                    rect = await region.bounding_box()
                    x,y=rect['x'],rect['y']
                    await page.mouse.move(x+rect['width']*.655, y+rect['height']*.82)
                    text = await tooltip.inner_text()
                    self.assertIn('2026年第3季度',text)
                    for label, n in [('平台渠道','22.68%'),('经销商渠道','17.48%'),('自营渠道','23.45%')]:
                        self.assertIn(n, await tooltip.locator('div').filter(has_text=label).inner_text())
                    await page.mouse.move(x+rect['width']-.5,y+rect['height']*.8)
                    last=await tooltip.inner_text()
                    self.assertIn('无数值',last)
                    self.assertIn('无数据点',last)
                    self.assertIn('0%',last)
                    box=await tooltip.bounding_box()
                    self.assertLessEqual(box['x']+box['width'],x+rect['width']+1)
                    self.assertGreaterEqual(box['x'],x-1)
                    await page.mouse.move(1,1)
                    self.assertFalse(await tooltip.is_visible())
                await region.focus()
                self.assertIn('-3.63%',await tooltip.inner_text())
                await page.keyboard.press('ArrowRight')
                self.assertIn('2026年第2季度',await tooltip.inner_text())
                await page.keyboard.press('Escape')
                self.assertFalse(await tooltip.is_visible())
            finally:
                await browser.close()

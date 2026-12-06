"""Period trends for reports that explicitly request the existing structured components."""
from .formatting import grouped_value
from .models import AnalysisError
from .period_trends import TREND_HELP, covered_lane_refs, covering_period_comparison, selected_trends, trend_catalog


def scenes_for_views(artifact, views):
    views = [view for view in views if view.get('trendRef')]
    if not views:
        return []
    catalog = trend_catalog(artifact)
    pair = covering_period_comparison(catalog)
    covered = covered_lane_refs(catalog, pair)
    requested = [(view, pair if view['trendRef'] in covered else view['trendRef']) for view in views]
    charts = selected_trends(catalog, [ref for _, ref in requested])
    scenes, drawn_pairs = [], set()
    for view, ref in requested:
        chart = charts[ref]
        if chart.get('periodComparison') and ref in drawn_pairs:
            continue
        if chart.get('periodComparison'):
            scenes.extend(budget_actual_scenes(view['viewId'], chart))
            drawn_pairs.add(ref)
        else:
            scenes.extend(series_scene(view['viewId'], chart, series) for series in chart['series'])
    return scenes


def budget_actual_scenes(view_id, chart):
    """Both representations use the same period slots; keep wide structured pages inside the viewer's limits."""
    periods, axis = chart['periods'], chart['barAxis']
    lanes = [{p['periodIndex']: p for p in line['points']} for line in chart['series']]
    left = max(66, 18 + 8 * max(len(grouped_value(t['label'])) for t in axis['ticks']))
    slot = max(56, 14 * max(len(p['axisLabel']) for p in periods) + 14)
    per_page = max(1, min(96, (9900 - left) // slot))
    for start in range(0, len(periods), per_page):
        window = periods[start:start + per_page]
        width = max(490, left + slot * len(window) + 14)
        step = (width - left - 14) / len(window)
        zero = 202 - 148 * axis['zero']
        marks, refs = [], []
        def label(x, y, text, tone='label'):
            marks.append(dict(kind='text', x=x, y=y, text=text, tone=tone))
        def line(x1, y1, x2, y2, tone):
            marks.append(dict(kind='line', x1=x1, y1=y1, x2=x2, y2=y2, tone=tone))
        def rect(x, y, w, h, tone, ref):
            marks.append(dict(kind='rect', x=x, y=y, width=w, height=h, tone=tone, rowKey=ref))
        for index, series in enumerate(chart['series']):
            x = 14 + index * 140
            line(x, 21, x+14, 21, ('label', 'positive')[index])
            label(x+18, 25, series['label'])
        if any(p.get('aboveBudget') for p in chart['series'][1]['points']):
            line(294, 21, 308, 21, 'negative')
            label(312, 25, '实际高于预算')
        for tick in axis['ticks']:
            y = 202 - 148 * tick['position']
            label(4, y+4, grouped_value(tick['label']))
            line(left, y, width-7, y, 'axis' if y == zero else 'surface')
        label(4, 259, '同期趋势')
        last = [None, None]
        for i, period in enumerate(window, start):
            mid = left + (i - start + .5) * step
            label(mid - len(period['axisLabel'])*5, 226, period['axisLabel'])
            for side, points in enumerate(lanes):
                p = points.get(i)
                x = mid-17 if side == 0 else mid+1
                if not p or p['value'] is None:
                    label(x, zero-4, '缺')
                    last[side] = None
                    continue
                ref, tone = p['ref'], ('label', 'positive')[side]
                refs.append(ref)
                y = 202 - 148 * p['barPosition']
                bar_tone = 'negative' if p.get('aboveBudget') else tone
                if y == zero:
                    line(x, zero, x+16, zero, bar_tone)
                else:
                    rect(x, min(zero, y), 16, abs(y-zero), bar_tone, ref)
                trend_y = 324 - 52 * p['barPosition']
                if last[side] and last[side][0] + 1 == period['order']:
                    line(last[side][1], last[side][2], mid, trend_y, tone)
                rect(mid-2, trend_y-2, 4, 4, tone, ref)
                last[side] = (period['order'], mid, trend_y)
        unit = f"（{chart['unit']}）" if chart['unit'] else ''
        yield {'type':'PERIOD_TREND', 'viewId':view_id, 'width':width, 'height':342, 'zeroBaseline':zero,
               'title':chart['metric'] + unit + ' · 逐期预算与实际对比',
               'description':' · '.join(x for x in (chart['context'], window[0]['label']+'至'+window[-1]['label']) if x),
               'primitives':marks, 'rowKeys':refs}


def series_scene(view_id, chart, series):
    periods = chart['periods']
    start, end = periods[0]['order'], periods[-1]['order']
    title = chart['metric'] + ('（' + chart['unit'] + '）' if chart['unit'] else '') + ' · ' + series['label']
    marks = [{'kind': 'text', 'x': 12, 'y': 16, 'text': chart['range'][1], 'tone': 'label'},
             {'kind': 'text', 'x': 12, 'y': 172, 'text': chart['range'][0], 'tone': 'label'}]
    last_tick = -1000
    for i, period in enumerate(periods):
        x = 80 + 460 * (period['order'] - start) / (end - start)
        if i in (0, len(periods) - 1) or x - last_tick >= 110 and 540 - x >= 110:
            marks.append({'kind': 'text', 'x': x - 36, 'y': 198, 'text': period['label'], 'tone': 'label'})
            last_tick = x
    previous, refs = None, []
    for point in series['points']:
        period = periods[point['periodIndex']]
        if point['value'] is None:
            previous = None
            continue
        x = 80 + 460 * (period['order'] - start) / (end - start)
        y = 162 - 136 * point['height']
        if previous and period['order'] == previous[0] + 1:
            marks.append({'kind': 'line', 'x1': previous[1], 'y1': previous[2], 'x2': x, 'y2': y, 'tone': 'positive'})
        marks.append({'kind': 'rect', 'x': x-2, 'y': y-2, 'width': 4, 'height': 4, 'tone': 'positive', 'rowKey': point['ref']})
        refs.append(point['ref'])
        previous = period['order'], x, y
    if len(marks) > 1000:
        raise AnalysisError('DIAGRAM_LIMIT', '所选时期序列超过固定组件的图元容量，可通过正文折线图交付完整序列。',
                            {'hint': TREND_HELP})
    return {'type': 'PERIOD_TREND', 'viewId': view_id, 'title': title, 'description': chart['context'],
            'width': 620, 'height': 210, 'zeroBaseline': 0, 'primitives': marks, 'rowKeys': refs}

// Both series use the same period slots and the same zero-based value scale.
function renderPeriodComparison(parent, chart, caption) {
    const periods = chart.periods;
    const [budget, actual] = chart.series;
    const lanes = chart.series.map(series => new Map(series.points.map(p => [p.periodIndex, p])));
    const colors = ['#91a1b6', '#185fa5', '#b6322d'];
    const figure = document.createElement('figure');
    figure.style.cssText = 'margin:0 0 1.4em;min-width:0;max-width:100%;font:inherit';
    parent.append(figure);
    const frequency = {Y:'逐月', J:'逐季', N:'逐年'}[periods[0].code[4]] || '逐期';
    const heading = frequency + '预算与实际对比';
    trendText(figure, 'figcaption', caption + ' · ' + periods[0].label + '至' + periods.at(-1).label).style.fontWeight = '600';
    const legend = document.createElement('div');
    legend.style.cssText = 'display:flex;flex-wrap:wrap;gap:.25em 1em;margin:.45em 0;color:#536479;font-size:.9em';
    figure.append(legend);
    const labels = [budget.label, actual.label];
    if (actual.points.some(p => p.aboveBudget)) labels.push('实际高于预算');
    labels.forEach((label, i) => {
        const item = document.createElement('span');
        item.style.cssText = 'display:inline-flex;align-items:center;gap:.35em';
        const swatch = document.createElement('i');
        swatch.style.cssText = 'width:.8em;height:.8em;border-radius:2px;background:'+colors[i];
        swatch.setAttribute('aria-hidden','true');
        item.append(swatch, label);
        legend.append(item);
    });
    const scroller = document.createElement('div');
    scroller.style.cssText = 'overflow-x:auto;max-width:100%';
    figure.append(scroller);
    const longestTick = Math.max(...chart.barAxis.ticks.map(t => groupedNumber(t.label).length));
    const labelWidth = periods.reduce((width, p) => Math.max(width, p.axisLabel.length), 0);
    const left = Math.max(54, 15 + longestTick * 8), top = 14, bottom = 187;
    const width = Math.max(300, left + periods.length * Math.max(48, 14 * labelWidth + 10) + 12);
    const slot = (width - left - 12) / periods.length, barWidth = Math.min(25, slot * .32);
    const y = position => bottom - (bottom - top) * position;
    const zero = y(chart.barAxis.zero);
    const svg = svgNode(scroller, 'svg', {viewBox:'0 0 '+width+' 224', role:'group', 'aria-label':heading,
        'data-period-comparison':'budget-actual'});
    svg.style.cssText = 'display:block;width:100%;height:auto;min-width:'+width+'px;max-width:none;margin:0;font:inherit';
    function label(parent, x, py, content, anchor) {
        const node = svgNode(parent, 'text', {x, y:py, 'text-anchor':anchor, style:'font:12px sans-serif;fill:#536479'});
        node.textContent = content;
        return node;
    }
    chart.barAxis.ticks.forEach(tick => {
        const py = y(tick.position);
        svgNode(svg, 'line', {x1:left, x2:width-6, y1:py, y2:py, stroke:tick.position === chart.barAxis.zero ? '#8a99a8' : '#e2e6ec'});
        label(svg, left-6, py+4, groupedNumber(tick.label), 'end');
    });
    const readout = trendText(figure, 'small', '选择时期可查看对应的预算数和实际数。');
    readout.setAttribute('aria-live', 'polite');
    const checks = [];
    periods.forEach((period, index) => {
        const mid = left + (index+.5) * slot;
        const points = lanes.map(lane => lane.get(index));
        const values = points.map((p,i) => chart.series[i].label+' '+(p?.value == null ? '无数据' : groupedNumber(p.value) + chart.unit));
        const text = [period.label, ...values, ...(points[1]?.aboveBudget ? ['实际高于预算'] : [])].join(' · ');
        const group = svgNode(svg, 'g', {tabindex:0, role:'img', 'aria-label':text, 'data-comparison-period':period.code});
        svgNode(group, 'title', {}).textContent = text;
        svgNode(group, 'rect', {x:mid-slot/2, y:top, width:slot, height:bottom-top+27, fill:'transparent'});
        const show = () => { readout.textContent = text; };
        group.addEventListener('focus', show);
        group.addEventListener('pointerenter', show);
        group.addEventListener('click', show);
        points.forEach((point, i) => {
            const x = i === 0 ? mid - barWidth - 1 : mid + 1;
            const side = i === 0 ? 'budget' : 'actual';
            if (point?.value == null) {
                const missing = label(group, x+barWidth/2, zero-4, '缺', 'middle');
                checks.push(() => rendered(missing) && missing.textContent === '缺');
                return;
            }
            const py = y(point.barPosition), height = Math.abs(py-zero);
            const color = colors[point.aboveBudget ? 2 : i];
            // An actual zero is a baseline tick. A missing amount has no numeric mark.
            const attrs = height ? {x, y:Math.min(py, zero), width:barWidth, height, fill:color}
                                 : {x1:x, x2:x+barWidth, y1:zero, y2:zero, stroke:color, 'stroke-width':2};
            const mark = svgNode(group, height ? 'rect' : 'line', {...attrs, 'data-comparison-side':side});
            checks.push(() => group.contains(mark) && rendered(mark)
                && Object.entries(attrs).every(([key,value]) => mark.getAttribute(key) === String(value)));
        });
        const tick = label(group, mid, bottom+21, period.axisLabel, 'middle');
        checks.push(() => svg.contains(group) && group.getAttribute('aria-label') === text && rendered(tick)
            && tick.textContent === period.axisLabel);
    });
    return () => visible(svg) && svg.querySelectorAll('[data-comparison-period]').length === periods.length
        && checks.every(check => check());
}

// The frozen named rows drive both the signed chart and its adjacent table.
addEventListener('DOMContentLoaded', () => {
    const style = document.createElement('style');
    style.textContent = `
          [data-markdown-comparison] .comparison-track{position:relative;min-width:0;height:1em;background:var(--soft)}
          .comparison-track>.comparison-bar{position:absolute;left:var(--comparison-zero);height:100%;background:var(--accent)}
          .comparison-track>.comparison-negative{background:var(--subtract)}
          .comparison-mixed .comparison-negative{transform:translateX(-100%)}
          .comparison-mixed .comparison-track::before{content:"";position:absolute;left:var(--comparison-zero);height:100%;border-left:1px solid var(--line)}
          .variance-plot{display:grid;grid-template-columns:minmax(7em,1fr) minmax(0,2fr) max-content;align-items:center;gap:.65em 1em;margin:.85em 0}
          .variance-plot .variance-row{display:contents}
          .variance-plot .variance-label{overflow-wrap:anywhere}
          .variance-plot .variance-amount{text-align:right;font-variant-numeric:tabular-nums}
          @media(max-width:600px){
            .variance-plot{grid-template-columns:minmax(0,1fr) max-content;gap:.3em .6em}
            .variance-plot .variance-track{grid-column:1/-1;grid-row:2;margin-bottom:.55em}
            .variance-plot .variance-row{display:grid;grid-column:1/-1;grid-template-columns:subgrid;align-items:center}
            .variance-plot .variance-amount{grid-column:2;grid-row:1}
          }`;
    document.head.append(style);
    for (const container of document.querySelectorAll('[data-markdown-comparison]')) {
        const setKey = container.dataset.markdownComparison;
        const dataset = window.analysisSets[setKey];
        const items = [];
        let extent;
        const variance = dataset.kind === 'BUDGET_VARIANCE';
        if (!variance) container.style.cssText = 'display:grid;grid-template-columns:minmax(4em,1fr) minmax(0,2fr) auto;align-items:center;gap:.5em';
        const rows = variance ? dataset.rows.slice(0, Number(container.dataset.visibleRows)) : dataset.rows;
        let positivePeak = 0;
        let negativePeak = 0;
        for (const row of rows) {
            const values = row.values;
            if (values.value == null) continue;
            const line = document.createElement('div');
            if (!variance) line.style.display = 'contents';
            const label = document.createElement('span');
            label.textContent = values.objectLabel || values.object || '空值';
            const track = document.createElement('div');
            track.className = 'comparison-track';
            const element = document.createElement('span');
            const value = Number(values.value);
            positivePeak = Math.max(positivePeak, value);
            negativePeak = Math.max(negativePeak, -value);
            element.className = value < 0 ? 'comparison-bar comparison-negative' : 'comparison-bar';
            track.append(element);
            const amount = document.createElement('span');
            if (variance) {
                line.className = 'variance-row';
                label.className = 'variance-label';
                track.classList.add('variance-track');
                amount.className = 'variance-amount';
            }
            line.append(label, track, amount);
            container.append(line);
            const binding = {setKey, factRef: values.factRef};
            window.analysisCharts.bindValueLabel(amount, binding);
            items.push({element, ...binding});
            extent = track;
        }
        if (!items.length) {
            container.textContent = '无可绘制的数值';
            // An empty ranking has no visible table rows. Its message represents the frozen empty set.
            if (dataset.kind === 'ORDERED' && !dataset.rows.length) container.dataset.analysisSet = setKey;
            continue;
        }
        const span = positivePeak + negativePeak;
        const mixed = positivePeak > 0 && negativePeak > 0;
        container.classList.toggle('comparison-mixed', mixed);
        container.style.setProperty('--comparison-zero', (mixed ? negativePeak / span * 100 : 0) + '%');
        if (negativePeak > 0 && !mixed) {
            const note = document.createElement('p');
            note.className = 'note';
            note.textContent = '负值按绝对值从左向右绘制。';
            container.before(note);
        }
        window.analysisCharts.bindLinearBars(items, {extent, maximum: span});
    }
});

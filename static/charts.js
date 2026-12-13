// Tooltip box for both charts: sits centered above (x, y) in the container and stays within its width.
// onMove(ev) looks up the point and calls show(); onHide() clears the caller's own marker.
// Mouse: gone on leave. Finger: stays after a tap, gone on a tap outside.
// On scrolling inside the container and on resize it disappears, because the point is then somewhere else.
function chartTip(box, onMove, onHide) {
  box.classList.add('chart-tip-host');
  const tip = document.createElement('div');
  tip.className = 'chart-tip';
  tip.hidden = true;
  tip.innerHTML = '<div class="chart-tip-title"></div><div class="chart-tip-val"></div>';
  box.appendChild(tip);
  const hide = () => { tip.hidden = true; onHide(); };
  box.addEventListener('pointermove', onMove);
  box.addEventListener('pointerdown', onMove);
  box.addEventListener('pointerleave', ev => { if (ev.pointerType !== 'touch') hide(); });
  document.addEventListener('pointerdown', ev => { if (!box.contains(ev.target)) hide(); });
  box.addEventListener('scroll', hide, true);      // e.g. heatmap swiped sideways
  window.addEventListener('resize', hide);         // chart is redrawn
  return {
    show(title, count, x, y) {
      tip.querySelector('.chart-tip-title').textContent = title;
      tip.querySelector('.chart-tip-val').textContent = (Number(count) === 1 ? NK_TEXT.article_one : NK_TEXT.article_many).replace('{n}', count);
      tip.hidden = false;
      const half = tip.offsetWidth / 2;
      tip.style.left = Math.min(box.clientWidth - half, Math.max(half, x)) + 'px';
      tip.style.top = y + 'px';
    },
  };
}

// Line chart for dashboard and statistics. data: [{label, title, count}]; colors only via tokens.
// Draws at the element's real width so that text and dots do not scale along.
// Mouse or finger over the chart show the nearest point with date (title) and count.
function lineChart(el, data, opts) {
  if (!el || !data || data.length < 2) return;
  opts = opts || {};
  const n = data.length;
  const plot = document.createElement('div');
  el.replaceChildren(plot);
  el.classList.add('line-chart');
  let geo = null;

  const draw = () => {
    const W = el.clientWidth || 560, H = opts.height || 130;
    const pL = 30, pR = 8, pT = 8, pB = 22, cW = W - pL - pR, cH = H - pT - pB;
    const maxV = Math.max(...data.map(d => d.count), 1);
    const cx = i => pL + (i / (n - 1)) * cW;
    const cy = v => pT + cH - (v / maxV) * cH;
    geo = {cx, cy, pL, cW};
    const pts = data.map((d, i) => cx(i) + ',' + cy(d.count)).join(' ');
    const area = cx(0) + ',' + (pT + cH) + ' ' + pts + ' ' + cx(n - 1) + ',' + (pT + cH);
    const grid = [0, .5, 1].map(f => {
      const y = cy(maxV * f);
      return `<line x1="${pL}" y1="${y}" x2="${W - pR}" y2="${y}" stroke="var(--card-border)" stroke-dasharray="3,3"/>
        <text x="${pL - 6}" y="${y + 4}" text-anchor="end" font-size="11" fill="var(--text-muted)">${f === 0 ? '0' : Math.round(maxV * f)}</text>`;
    }).join('');
    // at most as many labels as fit side by side
    const step = Math.max(1, Math.ceil(n / Math.max(2, Math.floor(cW / 64))));
    const labels = data.map((d, i) => {
      if (i % step !== 0) return '';
      const anchor = i === 0 ? 'start' : (i === n - 1 ? 'end' : 'middle');
      return `<text x="${cx(i)}" y="${H - 4}" text-anchor="${anchor}" font-size="11" fill="var(--text-muted)">${d.label}</text>`;
    }).join('');
    const dots = n <= 31 ? data.map((d, i) => d.count > 0
      ? `<circle cx="${cx(i)}" cy="${cy(d.count)}" r="3.5" fill="var(--accent)"/>` : '').join('') : '';
    plot.innerHTML = `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" style="display:block" role="img" aria-label="${opts.label || ''}">
      ${grid}
      <polyline points="${area}" fill="var(--accent-tint-strong)" stroke="none"/>
      <polyline points="${pts}" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>
      ${dots}${labels}
      <line class="lc-guide" y1="${pT}" y2="${pT + cH}" stroke="var(--text-muted)" stroke-dasharray="2,3" visibility="hidden"/>
      <circle class="lc-hover" r="5" fill="var(--accent)" stroke="var(--card-bg)" stroke-width="2" visibility="hidden"/>
    </svg>`;
  };

  const tip = chartTip(el, ev => {
    if (!geo) return;
    const box = el.getBoundingClientRect();
    const i = Math.min(n - 1, Math.max(0, Math.round((ev.clientX - box.left - geo.pL) / geo.cW * (n - 1))));
    const d = data[i], x = geo.cx(i), y = geo.cy(d.count);
    const guide = plot.querySelector('.lc-guide'), dot = plot.querySelector('.lc-hover');
    guide.setAttribute('x1', x); guide.setAttribute('x2', x); guide.setAttribute('visibility', 'visible');
    dot.setAttribute('cx', x); dot.setAttribute('cy', y); dot.setAttribute('visibility', 'visible');
    tip.show(d.title || d.label, d.count, x, y);
  }, () => plot.querySelectorAll('.lc-guide, .lc-hover').forEach(s => s.setAttribute('visibility', 'hidden')));

  draw();
  let t;
  window.addEventListener('resize', () => { clearTimeout(t); t = setTimeout(draw, 150); });
}

// Heatmap on /stats: the same box as for the line chart, for the cell under mouse or finger.
// Cells carry data-title and data-count; the box lives in the container so that .table-wrap does not clip it.
function heatmapTips(box) {
  if (!box) return;
  let cur = null;
  const tip = chartTip(box, ev => {
    const cell = ev.target.closest('[data-title]');
    if (!cell || !box.contains(cell) || cell === cur) return;   // gaps between cells: box stays put
    if (cur) cur.classList.remove('is-hover');
    cur = cell;
    cell.classList.add('is-hover');
    const b = box.getBoundingClientRect(), c = cell.getBoundingClientRect();
    tip.show(cell.dataset.title, cell.dataset.count, c.left - b.left + c.width / 2, c.top - b.top);
  }, () => {
    if (cur) cur.classList.remove('is-hover');
    cur = null;
  });
}

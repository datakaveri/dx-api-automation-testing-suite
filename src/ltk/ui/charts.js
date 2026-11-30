/* ltk mini chart library - inline SVG, no dependencies, works from file:// */
(function (global) {
  'use strict';
  const NS = 'http://www.w3.org/2000/svg';
  const el = (tag, attrs, parent) => {
    const e = document.createElementNS(NS, tag);
    for (const k in attrs || {}) if (attrs[k] !== undefined && attrs[k] !== null) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  };
  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const fmtNum = (v, d) => {
    if (v === null || v === undefined || Number.isNaN(v)) return '–';
    const a = Math.abs(v);
    if (d !== undefined) return v.toFixed(d);
    if (a >= 10000) return (v / 1000).toFixed(0) + 'k';
    if (a >= 1000) return (v / 1000).toFixed(1) + 'k';
    if (a >= 100) return v.toFixed(0);
    if (a >= 10) return v.toFixed(1);
    return v.toFixed(2).replace(/\.?0+$/, '') || '0';
  };
  const fmtT = (s) => {
    s = Math.round(s);
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
    return h ? `${h}h${String(m).padStart(2, '0')}` : m ? `${m}m${x ? String(x).padStart(2, '0') : ''}` : `${x}s`;
  };
  function niceTicks(min, max, n) {
    if (!(max > min)) { max = min + 1; }
    const span = max - min;
    const step0 = span / Math.max(1, n);
    const mag = Math.pow(10, Math.floor(Math.log10(step0)));
    const norm = step0 / mag;
    const step = (norm < 1.5 ? 1 : norm < 3 ? 2 : norm < 7 ? 5 : 10) * mag;
    const out = [];
    for (let v = Math.ceil(min / step) * step; v <= max + 1e-9; v += step) out.push(+v.toFixed(10));
    return out;
  }
  function timeTicks(max, n) {
    const steps = [10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600];
    const step = steps.find((s) => max / s <= n) || 43200;
    const out = [];
    for (let v = 0; v <= max; v += step) out.push(v);
    return out;
  }

  let tipEl = null;
  function tip() {
    if (!tipEl) {
      tipEl = document.createElement('div');
      tipEl.className = 'ltk-tip';
      document.body.appendChild(tipEl);
    }
    return tipEl;
  }

  /**
   * lineChart(container, {
   *   x: [..seconds..] | categories, series: [{name, values, color, dash, type:'line'|'bar'|'area', axis:'left'|'right', width}],
   *   yLabel, y2Label, height, xType:'time'|'num'|'cat', hLines:[{y, label, color}], bands:[{x0,x1,color,label}],
   *   vLines:[{x,label}], yMin, yMax, y2Max, stacked: bool (bars), legend: true, xLabel
   * })
   */
  function lineChart(container, o) {
    container.innerHTML = '';
    const W = Math.max(320, container.clientWidth || 640);
    const H = o.height || 240;
    const hasR = o.series.some((s) => s.axis === 'right');
    const m = { t: 12, r: hasR ? 52 : 16, b: o.xLabel ? 40 : 28, l: 54 };
    const svg = el('svg', { width: W, height: H, viewBox: `0 0 ${W} ${H}`, class: 'ltk-chart', role: 'img' }, container);
    const iw = W - m.l - m.r, ih = H - m.t - m.b;
    const xs = o.x;
    const n = xs.length;
    if (!n) {
      el('text', { x: W / 2, y: H / 2, 'text-anchor': 'middle', class: 'ltk-muted' }, svg).textContent = 'no data';
      return;
    }
    const cat = o.xType === 'cat';
    const xMin = cat ? 0 : Math.min(...xs), xMax = cat ? n - 1 : Math.max(...xs);
    const X = (v, i) => m.l + (cat ? (n === 1 ? iw / 2 : (i / (n - 1)) * iw) : xMax === xMin ? iw / 2 : ((v - xMin) / (xMax - xMin)) * iw);
    const axisMax = (axis) => {
      let mx = -Infinity, mn = Infinity;
      const stackSum = new Array(n).fill(0);
      for (const s of o.series.filter((s) => (s.axis || 'left') === axis)) {
        s.values.forEach((v, i) => {
          if (v === null || v === undefined) return;
          if (o.stacked && s.type === 'bar') stackSum[i] += v;
          mx = Math.max(mx, v); mn = Math.min(mn, v);
        });
      }
      if (o.stacked) mx = Math.max(mx, ...stackSum);
      if (axis === 'left') (o.hLines || []).forEach((h) => (mx = Math.max(mx, h.y * 1.05)));
      if (mx === -Infinity) { mx = 1; mn = 0; }
      return [Math.min(0, mn), mx <= 0 ? 1 : mx * 1.08];
    };
    let [l0, l1] = axisMax('left');
    if (o.yMax !== undefined) l1 = o.yMax;
    if (o.yMin !== undefined) l0 = o.yMin;
    let [r0, r1] = hasR ? axisMax('right') : [0, 1];
    if (o.y2Max !== undefined) r1 = o.y2Max;
    const Y = (v) => m.t + ih - ((v - l0) / (l1 - l0 || 1)) * ih;
    const Y2 = (v) => m.t + ih - ((v - r0) / (r1 - r0 || 1)) * ih;

    const g = el('g', {}, svg);
    // bands (incidents) under everything
    for (const b of o.bands || []) {
      const x0 = X(b.x0), x1 = X(b.x1);
      el('rect', { x: Math.max(m.l, x0), y: m.t, width: Math.max(2, Math.min(m.l + iw, x1) - Math.max(m.l, x0)), height: ih, fill: b.color || css('--band'), opacity: 0.9 }, g);
    }
    // grid + y axis
    for (const v of niceTicks(l0, l1, 5)) {
      el('line', { x1: m.l, x2: m.l + iw, y1: Y(v), y2: Y(v), class: 'ltk-grid' }, g);
      el('text', { x: m.l - 6, y: Y(v) + 4, 'text-anchor': 'end', class: 'ltk-axis' }, g).textContent = fmtNum(v);
    }
    if (hasR) {
      for (const v of niceTicks(r0, r1, 5)) {
        el('text', { x: m.l + iw + 6, y: Y2(v) + 4, 'text-anchor': 'start', class: 'ltk-axis' }, g).textContent = fmtNum(v);
      }
    }
    // x axis
    if (cat) {
      const every = Math.ceil(n / Math.max(1, Math.floor(iw / 70)));
      xs.forEach((v, i) => {
        if (i % every) return;
        el('text', { x: X(v, i), y: m.t + ih + 16, 'text-anchor': 'middle', class: 'ltk-axis' }, g).textContent = String(v).slice(0, 14);
      });
    } else {
      const ticks = o.xType === 'time' ? timeTicks(xMax, Math.max(2, Math.floor(iw / 80))) : niceTicks(xMin, xMax, Math.max(2, Math.floor(iw / 80)));
      for (const v of ticks) {
        if (v < xMin || v > xMax) continue;
        el('text', { x: X(v), y: m.t + ih + 16, 'text-anchor': 'middle', class: 'ltk-axis' }, g).textContent = o.xType === 'time' ? fmtT(v) : fmtNum(v);
      }
    }
    el('line', { x1: m.l, x2: m.l + iw, y1: m.t + ih, y2: m.t + ih, class: 'ltk-baseline' }, g);
    if (o.yLabel) el('text', { x: 12, y: m.t + ih / 2, transform: `rotate(-90 12 ${m.t + ih / 2})`, 'text-anchor': 'middle', class: 'ltk-axis-label' }, g).textContent = o.yLabel;
    if (o.y2Label && hasR) el('text', { x: W - 8, y: m.t + ih / 2, transform: `rotate(90 ${W - 8} ${m.t + ih / 2})`, 'text-anchor': 'middle', class: 'ltk-axis-label' }, g).textContent = o.y2Label;
    if (o.xLabel) el('text', { x: m.l + iw / 2, y: H - 6, 'text-anchor': 'middle', class: 'ltk-axis-label' }, g).textContent = o.xLabel;
    // stage boundaries
    for (const v of o.vLines || []) {
      if (v.x <= xMin || v.x >= xMax) continue;
      el('line', { x1: X(v.x), x2: X(v.x), y1: m.t, y2: m.t + ih, class: 'ltk-vline' }, g);
    }
    // bars
    const bars = o.series.filter((s) => s.type === 'bar');
    const bw = Math.max(1, (iw / n) * (o.stacked ? 0.85 : 0.85 / Math.max(1, bars.length)));
    const stackBase = new Array(n).fill(0);
    bars.forEach((s, si) => {
      const Yf = s.axis === 'right' ? Y2 : Y;
      s.values.forEach((v, i) => {
        if (!v) return;
        const x = X(xs[i], i) - (o.stacked ? bw / 2 : (bw * bars.length) / 2 - si * bw);
        const y0 = o.stacked ? stackBase[i] : 0;
        const top = Yf(y0 + v), bottom = Yf(y0);
        el('rect', { x, y: top, width: bw, height: Math.max(0.5, bottom - top), fill: s.color, opacity: s.opacity || 0.85, rx: bw > 6 ? 1.5 : 0 }, g);
        if (o.stacked) stackBase[i] += v;
      });
    });
    // lines / areas
    for (const s of o.series.filter((s) => s.type !== 'bar')) {
      const Yf = s.axis === 'right' ? Y2 : Y;
      let d = '', started = false;
      s.values.forEach((v, i) => {
        if (v === null || v === undefined) { started = false; return; }
        d += `${started ? 'L' : 'M'}${X(xs[i], i).toFixed(1)},${Yf(v).toFixed(1)}`;
        started = true;
      });
      if (s.type === 'area' && d) {
        const first = s.values.findIndex((v) => v !== null && v !== undefined);
        let last = s.values.length - 1;
        while (last > 0 && (s.values[last] === null || s.values[last] === undefined)) last--;
        el('path', { d: `${d}L${X(xs[last], last)},${Yf(0)}L${X(xs[first], first)},${Yf(0)}Z`, fill: s.color, opacity: 0.12 }, g);
      }
      el('path', { d, fill: 'none', stroke: s.color, 'stroke-width': s.width || 2, 'stroke-dasharray': s.dash || null, 'stroke-linejoin': 'round', 'stroke-linecap': 'round' }, g);
      if (s.dots) s.values.forEach((v, i) => v !== null && v !== undefined && el('circle', { cx: X(xs[i], i), cy: Yf(v), r: 3.5, fill: s.color }, g));
    }
    for (const h of o.hLines || []) {
      if (h.y < l0 || h.y > l1) continue;
      el('line', { x1: m.l, x2: m.l + iw, y1: Y(h.y), y2: Y(h.y), stroke: h.color || css('--bad'), 'stroke-dasharray': '5 4', 'stroke-width': 1.2 }, g);
      el('text', { x: m.l + iw - 4, y: Y(h.y) - 4, 'text-anchor': 'end', class: 'ltk-hlabel', fill: h.color || css('--bad') }, g).textContent = h.label || '';
    }
    // legend
    if (o.legend !== false) {
      const lg = document.createElement('div');
      lg.className = 'ltk-legend';
      for (const s of o.series) {
        const it = document.createElement('span');
        it.innerHTML = `<i style="background:${s.color};${s.dash ? 'opacity:.6' : ''}"></i>${s.name}`;
        lg.appendChild(it);
      }
      for (const b of (o.bands || []).slice(0, 1)) {
        const it = document.createElement('span');
        it.innerHTML = `<i style="background:${b.color || css('--band')}"></i>${b.label || 'incident'}`;
        lg.appendChild(it);
      }
      container.appendChild(lg);
    }
    // hover crosshair + tooltip
    const cross = el('line', { y1: m.t, y2: m.t + ih, class: 'ltk-cross', visibility: 'hidden' }, svg);
    const hit = el('rect', { x: m.l, y: m.t, width: iw, height: ih, fill: 'transparent' }, svg);
    const T = tip();
    hit.addEventListener('mousemove', (ev) => {
      const rect = svg.getBoundingClientRect();
      const px = ev.clientX - rect.left;
      let best = 0, bd = Infinity;
      xs.forEach((v, i) => { const d = Math.abs(X(v, i) - px); if (d < bd) { bd = d; best = i; } });
      cross.setAttribute('x1', X(xs[best], best)); cross.setAttribute('x2', X(xs[best], best));
      cross.setAttribute('visibility', 'visible');
      const head = cat ? xs[best] : o.xType === 'time' ? fmtT(xs[best]) : fmtNum(xs[best]);
      const extra = o.extra ? o.extra(best) : '';
      T.innerHTML = `<b>${head}</b>${extra ? `<div class="ltk-muted">${extra}</div>` : ''}` +
        o.series.map((s) => `<div><i style="background:${s.color}"></i>${s.name}: <b>${fmtNum(s.values[best])}</b>${s.unit || ''}</div>`).join('');
      T.style.display = 'block';
      const tx = ev.clientX + 14, ty = ev.clientY + 12;
      T.style.left = Math.min(tx, window.innerWidth - T.offsetWidth - 8) + 'px';
      T.style.top = Math.min(ty, window.innerHeight - T.offsetHeight - 8) + 'px';
    });
    hit.addEventListener('mouseleave', () => { T.style.display = 'none'; cross.setAttribute('visibility', 'hidden'); });
  }

  global.LtkCharts = { lineChart, fmtNum, fmtT };
})(window);

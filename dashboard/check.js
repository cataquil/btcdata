
  dash.calc('summary', {
    title: 'Price and totals',
    description: 'Snapshot price worked back from a bucket\'s distance, plus long and short totals and the largest bucket on each side.',
    inputs: ['levels'],
    fn: (levels) => {
      const rows = levels.map((r) => ({ low: +r.bucket_low, high: +r.bucket_high, side: r.side, usd: +r.liq_usd, dist: +r.dist_pct }));
      if (!rows.length) return [];
      const r0 = rows[0];
      const mid = ((r0.low + r0.high) / 2) / (1 + r0.dist / 100);
      const longs = rows.filter((r) => r.side === 'LONG');
      const shorts = rows.filter((r) => r.side === 'SHORT');
      const top = (a) => a.reduce((m, r) => (r.usd > m.usd ? r : m), { usd: 0, low: null, high: null, dist: null });
      const lt = top(longs), st = top(shorts);
      return [{
        mid: Math.round(mid * 10) / 10,
        long_total: longs.reduce((s, r) => s + r.usd, 0),
        short_total: shorts.reduce((s, r) => s + r.usd, 0),
        long_top_usd: lt.usd, long_top_low: lt.low, long_top_high: lt.high, long_top_dist: lt.dist,
        short_top_usd: st.usd, short_top_low: st.low, short_top_high: st.high, short_top_dist: st.dist,
      }];
    },
  });

  window.lmFmt = {
    usd: (v) => '$' + d3.format('.3~s')(v).replace('G', 'B'),
    px: (v) => '$' + d3.format(',.0f')(v),
    pct: (v) => d3.format('+.1f')(v) + '%',
  };
  window.lmColor = { SHORT: dash.colors[1], LONG: dash.colors[0] };

  function lmSummary() {
    const s = dash.data('summary');
    return s.status === 'ok' && Array.isArray(s.data) && s.data.length ? s.data[0] : null;
  }
  function lmText(el, key, fmt) {
    const r = lmSummary();
    if (!r) { if (dash.data('summary').status !== 'loading') { el.classList.remove('dash-skeleton'); el.textContent = '—'; } return; }
    el.classList.remove('dash-skeleton');
    el.textContent = fmt(r);
  }
  dash.draw('mid', (el) => lmText(el, 'mid', (r) => lmFmt.px(r.mid)));
  dash.draw('longTop', (el) => lmText(el, 'long', (r) => lmFmt.usd(r.long_top_usd)));
  dash.draw('longTopPx', (el) => lmText(el, 'long', (r) => `${lmFmt.px(r.long_top_low)}–${lmFmt.px(r.long_top_high)} (${lmFmt.pct(r.long_top_dist)})`));
  dash.draw('shortTop', (el) => lmText(el, 'short', (r) => lmFmt.usd(r.short_top_usd)));
  dash.draw('shortTopPx', (el) => lmText(el, 'short', (r) => `${lmFmt.px(r.short_top_low)}–${lmFmt.px(r.short_top_high)} (${lmFmt.pct(r.short_top_dist)})`));
  dash.draw('longTotal', (el) => lmText(el, 'lt', (r) => lmFmt.usd(r.long_total)));
  dash.draw('shortTotal', (el) => lmText(el, 'st', (r) => lmFmt.usd(r.short_total)));
  dash.draw('swShort', (el) => { el.style.background = lmColor.SHORT; });
  dash.draw('swLong', (el) => { el.style.background = lmColor.LONG; });

  dash.draw('ladder', (el) => {
    const src = dash.data('levels');
    const sum = lmSummary();
    if (src.status !== 'ok' || !sum) {
      el.replaceChildren();
      if (src.status === 'error') { const p = document.createElement('p'); p.className = 'lm-err'; p.textContent = 'The level data failed to load.'; el.append(p); }
      else el.textContent = '—';
      return;
    }
    const rows = src.data.map((r) => ({ low: +r.bucket_low, high: +r.bucket_high, side: r.side, usd: +r.liq_usd, n: +r.wallets, dist: +r.dist_pct }));
    const step = rows.length ? rows[0].high - rows[0].low : 250;
    const lo = Math.min(d3.min(rows, (r) => r.low), Math.floor(sum.mid / step) * step);
    const hi = Math.max(d3.max(rows, (r) => r.low), Math.floor(sum.mid / step) * step);
    const buckets = d3.range(hi, lo - step / 2, -step); // top = highest price
    const byLow = new Map(rows.map((r) => [r.low, r]));

    const W = el.clientWidth || 600;
    const barH = buckets.length > 80 ? 6 : 9;
    const m = { top: 8, right: 64, bottom: 28, left: 0 };
    el.replaceChildren();
    const svg = d3.select(el).append('svg').attr('role', 'img')
      .attr('aria-label', `Horizontal bars of BTC liquidation dollars by price bucket from ${lmFmt.px(lo)} to ${lmFmt.px(hi + step)}, shorts above and longs below a price of ${lmFmt.px(sum.mid)}.`);
    // measure widest tick label for the left margin
    const probe = svg.append('text').text('$00,000');
    m.left = Math.ceil(probe.node().getComputedTextLength() || 48) + 12;
    probe.remove();
    const H = buckets.length * barH;
    svg.attr('viewBox', `0 0 ${W} ${H + m.top + m.bottom}`).attr('height', H + m.top + m.bottom);

    const y = d3.scaleBand().domain(buckets).range([m.top, m.top + H]).paddingInner(0.2);
    const x = d3.scaleLinear().domain([0, d3.max(rows, (r) => r.usd) || 1]).nice().range([m.left, W - m.right]);

    const xTicks = Math.max(2, Math.floor((W - m.left - m.right) / 90));
    svg.append('g').attr('class', 'lm-grid').attr('transform', `translate(0,${m.top + H})`)
      .call(d3.axisBottom(x).ticks(xTicks).tickSize(-H).tickFormat(''));
    svg.append('g').attr('class', 'lm-axis').attr('transform', `translate(0,${m.top + H})`)
      .call(d3.axisBottom(x).ticks(xTicks).tickFormat((v) => lmFmt.usd(v)));
    const labelEvery = Math.max(1, Math.ceil(16 / barH));
    svg.append('g').attr('class', 'lm-axis').attr('transform', `translate(${m.left},0)`)
      .call(d3.axisLeft(y).tickValues(buckets.filter((b) => b % (step * labelEvery * 4 >= 1000 ? step * labelEvery * 4 : 1000) === 0))
        .tickFormat((v) => lmFmt.px(v)).tickSizeOuter(0));

    const bars = svg.append('g').selectAll('rect').data(buckets.filter((b) => byLow.has(b)).map((b) => byLow.get(b))).join('rect')
      .attr('x', x(0)).attr('y', (d) => y(d.low)).attr('height', y.bandwidth())
      .attr('width', (d) => Math.max(2, x(d.usd) - x(0))).attr('rx', Math.min(2, y.bandwidth() / 2))
      .style('fill', (d) => lmColor[d.side])
      .attr('data-source', 'levels').attr('data-field', 'liq_usd')
      .attr('data-where', (d) => `bucket_low=${d.low}&side=${d.side}`);

    // value labels on the 6 largest bars
    const big = rows.slice().sort((a, b) => b.usd - a.usd).slice(0, 6);
    svg.append('g').selectAll('text').data(big).join('text')
      .attr('x', (d) => x(d.usd) + 4).attr('y', (d) => y(d.low) + y.bandwidth() / 2).attr('dy', '0.35em')
      .text((d) => lmFmt.usd(d.usd));

    // price line: position within the band scale by interpolation
    const yPrice = (p) => { const top = y(Math.floor(p / step) * step); return top + y.step() * (1 - (p % step) / step) - (y.step() - y.bandwidth()) / 2; };
    const mid = svg.append('g').attr('class', 'lm-mid');
    const my = yPrice(sum.mid);
    mid.append('line').attr('x1', m.left).attr('x2', W - m.right + 4).attr('y1', my).attr('y2', my);
    mid.append('text').attr('x', W - m.right + 6).attr('y', my).attr('dy', '0.35em').text(lmFmt.px(sum.mid));

    // tooltip
    const tip = document.createElement('div'); tip.className = 'lm-tip'; tip.hidden = true; el.append(tip);
    const hit = svg.append('g').selectAll('rect').data(buckets.filter((b) => byLow.has(b)).map((b) => byLow.get(b))).join('rect')
      .attr('x', m.left).attr('width', W - m.left - m.right).attr('y', (d) => y(d.low) - (y.step() - y.bandwidth()) / 2)
      .attr('height', y.step()).style('fill', 'transparent');
    hit.on('pointermove', (ev, d) => {
      tip.replaceChildren();
      const a = document.createElement('div'); a.textContent = `${lmFmt.px(d.low)}–${lmFmt.px(d.high)} · ${d.side === 'LONG' ? 'Long' : 'Short'} liquidations`;
      const b = document.createElement('div'); b.textContent = `${d3.format('$,.0f')(d.usd)} from ${d.n} wallet${d.n === 1 ? '' : 's'}`;
      const c = document.createElement('div'); c.className = 'lm-tip-muted'; c.textContent = `${lmFmt.pct(d.dist)} from price`;
      tip.append(a, b, c); tip.hidden = false;
      const [px, py] = d3.pointer(ev, el);
      const tw = tip.offsetWidth;
      tip.style.left = Math.max(0, Math.min(px + 12, el.clientWidth - tw)) + 'px';
      tip.style.top = (py + 14) + 'px';
    }).on('pointerleave', () => { tip.hidden = true; });
  });

  // ---------- overnight ----------
  const lmTime = (s) => new Date(s);
  const lmHM = d3.utcFormat('%b %-d %H:%M');

  dash.calc('overnight', {
    title: 'Range since the scanner started',
    description: 'Price range from the 15-minute candles during the scanner\'s reports, and how far that range stayed from the largest long and short liquidation buckets.',
    inputs: ['candles', 'history'],
    fn: (candles, history) => {
      if (!history.length || !candles.length) return [];
      const h = history.map((r) => ({ t: lmTime(r.time_utc), mid: +r.mid, lt: +r.long_top_low, lu: +r.long_top_usd, st: +r.short_top_low, su: +r.short_top_usd }));
      const t0 = h[0].t, t1 = h[h.length - 1].t;
      const c = candles.map((r) => ({ t: lmTime(r.time_utc), hi: +r.high, lo: +r.low }))
        .filter((r) => r.t >= new Date(+t0 - 15 * 60e3) && r.t <= t1);
      if (!c.length) return [];
      const low = d3.min(c, (r) => r.lo), high = d3.max(c, (r) => r.hi);
      const last = h[h.length - 1], first = h[0];
      const step = 250;
      return [{
        from: lmHM(t0), to: lmHM(t1), low, high, mid: last.mid,
        long0_low: first.lt, long0_usd: first.lu, short0_low: first.st, short0_usd: first.su,
        long_hit: low <= first.lt + step, short_hit: high >= first.st,
        long_now_pct: (last.mid - (last.lt + step)) / last.mid * 100,
        short_now_pct: (last.st - last.mid) / last.mid * 100,
        long_low: last.lt, long_usd: last.lu, short_low: last.st, short_usd: last.su,
        long_gap_pct: (low - (last.lt + step)) / low * 100,
        short_gap_pct: (last.st - high) / high * 100,
        long_same: h.every((r) => r.lt === last.lt), short_same: h.every((r) => r.st === last.st),
        long_min: d3.min(h, (r) => r.lu), long_max: d3.max(h, (r) => r.lu),
        short_min: d3.min(h, (r) => r.su), short_max: d3.max(h, (r) => r.su),
      }];
    },
  });

  function lmOn() {
    const s = dash.data('overnight');
    return s.status === 'ok' && Array.isArray(s.data) && s.data.length ? s.data[0] : null;
  }
  function lmOnText(el, fmt) {
    const r = lmOn();
    if (!r) { if (dash.data('overnight').status !== 'loading') { el.classList.remove('dash-skeleton'); el.textContent = '—'; } return; }
    el.classList.remove('dash-skeleton');
    el.textContent = fmt(r);
  }
  dash.draw('onFrom', (el) => lmOnText(el, (r) => r.from));
  dash.draw('onTo', (el) => lmOnText(el, (r) => r.to));
  dash.draw('onLow', (el) => lmOnText(el, (r) => lmFmt.px(r.low)));
  dash.draw('onHigh', (el) => lmOnText(el, (r) => lmFmt.px(r.high)));
  dash.draw('onHeld', (el) => lmOnText(el, (r) => {
    const pct = d3.format('.1f');
    const start = (name, lo, usd, hit, edge) => hit
      ? `Price went through the ${lmFmt.usd(usd)} ${name} cluster that sat at ${lmFmt.px(lo)} when the scanner started (${edge}).`
      : `Price never reached the ${lmFmt.usd(usd)} ${name} cluster that sat at ${lmFmt.px(lo)} when the scanner started.`;
    const now = (name, same, lo, usd, gap, dir) => same
      ? `It is still the largest ${name} bucket, ${pct(gap)}% ${dir} the latest price.`
      : `The largest ${name} bucket is now ${lmFmt.usd(usd)} at ${lmFmt.px(lo)}, ${pct(gap)}% ${dir} the latest price of ${lmFmt.px(r.mid)}.`;
    return [
      start('long', r.long0_low, r.long0_usd, r.long_hit, `low ${lmFmt.px(r.low)}`),
      now('long', r.long_same, r.long_low, r.long_usd, r.long_now_pct, 'below'),
      start('short', r.short0_low, r.short0_usd, r.short_hit, `high ${lmFmt.px(r.high)}`),
      now('short', r.short_same, r.short_low, r.short_usd, r.short_now_pct, 'above'),
    ].join(' ');
  }));
  dash.draw('swPrice', (el) => { el.style.background = 'var(--color-fg)'; });
  ['swShort2', 'swShort3'].forEach((k) => dash.draw(k, (el) => { el.style.background = lmColor.SHORT; }));
  ['swLong2', 'swLong3'].forEach((k) => dash.draw(k, (el) => { el.style.background = lmColor.LONG; }));

  function lmEmpty(el, src) {
    el.replaceChildren();
    if (src.status === 'error') { const p = document.createElement('p'); p.className = 'lm-err'; p.textContent = 'This data failed to load.'; el.append(p); }
    else el.textContent = '—';
  }
  function lmFrame(el, H, label) {
    const W = el.clientWidth || 600;
    el.replaceChildren();
    const svg = d3.select(el).append('svg').attr('role', 'img').attr('aria-label', label)
      .attr('viewBox', `0 0 ${W} ${H}`).attr('height', H);
    const probe = svg.append('text').text('$000.0M');
    const left = Math.ceil(probe.node().getComputedTextLength() || 48) + 12;
    probe.remove();
    return { svg, W, left };
  }
  function lmTip(el) { const tip = document.createElement('div'); tip.className = 'lm-tip'; tip.hidden = true; el.append(tip); return tip; }
  function lmPlaceTip(el, tip, ev, lines) {
    tip.replaceChildren(...lines.map(([t, muted]) => { const d = document.createElement('div'); if (muted) d.className = 'lm-tip-muted'; d.textContent = t; return d; }));
    tip.hidden = false;
    const [px, py] = d3.pointer(ev, el);
    tip.style.left = Math.max(0, Math.min(px + 12, el.clientWidth - tip.offsetWidth)) + 'px';
    tip.style.top = (py + 14) + 'px';
  }

  dash.draw('priceChart', (el) => {
    const cs = dash.data('candles'), hs = dash.data('history');
    if (cs.status !== 'ok' || hs.status !== 'ok' || !hs.data.length) { lmEmpty(el, cs.status === 'error' ? cs : hs); return; }
    const hist = hs.data.map((r) => ({ t: lmTime(r.time_utc), lt: +r.long_top_low, lu: +r.long_top_usd, st: +r.short_top_low, su: +r.short_top_usd }));
    const t0 = hist[0].t, t1 = hist[hist.length - 1].t;
    const c = cs.data.map((r) => ({ t: new Date(+lmTime(r.time_utc) + 7.5 * 60e3), o: +r.open, hi: +r.high, lo: +r.low, cl: +r.close }))
      .filter((r) => r.t >= t0 && r.t <= t1);
    const step = 250;
    const H = 320, m = { top: 10, right: 12, bottom: 28 };
    const { svg, W, left } = lmFrame(el, H, `Line chart of BTC price from ${lmHM(t0)} to ${lmHM(t1)} UTC, with the largest long-liquidation bucket below and the largest short-liquidation bucket above.`);
    m.left = left;
    const x = d3.scaleUtc().domain([t0, t1]).range([m.left, W - m.right]);
    const yLo = Math.min(d3.min(hist, (r) => r.lt), d3.min(c, (r) => r.lo) || Infinity) - step;
    const yHi = Math.max(d3.max(hist, (r) => r.st) + step, d3.max(c, (r) => r.hi) || -Infinity) + step;
    const y = d3.scaleLinear().domain([yLo, yHi]).nice().range([H - m.bottom, m.top]);
    const xt = Math.max(2, Math.floor((W - m.left - m.right) / 80));
    svg.append('g').attr('class', 'lm-grid').attr('transform', `translate(${m.left},0)`).call(d3.axisLeft(y).ticks(6).tickSize(-(W - m.left - m.right)).tickFormat(''));
    svg.append('g').attr('class', 'lm-axis').attr('transform', `translate(0,${H - m.bottom})`).call(d3.axisBottom(x).ticks(xt).tickFormat(lmHM));
    svg.append('g').attr('class', 'lm-axis').attr('transform', `translate(${m.left},0)`).call(d3.axisLeft(y).ticks(6).tickFormat(lmFmt.px).tickSizeOuter(0));

    // cluster bands, stepped through the night
    const band = (key, side) => {
      svg.append('path').datum(hist)
        .attr('d', d3.area().curve(d3.curveStepAfter).x((d) => x(d.t)).y0((d) => y(d[key])).y1((d) => y(d[key] + step)))
        .style('fill', lmColor[side]).attr('data-source', 'history').attr('data-field', key);
      const l = hist[hist.length - 1];
      const usdKey = side === 'LONG' ? 'lu' : 'su';
      svg.append('text').attr('class', 'lm-lbl').attr('x', m.left + 6)
        .attr('y', side === 'LONG' ? y(l[key]) + 14 : y(l[key] + step) - 6)
        .text(`${lmFmt.usd(l[usdKey])} of ${side === 'LONG' ? 'longs' : 'shorts'} at ${lmFmt.px(l[key])}–${lmFmt.px(l[key] + step)}`);
    };
    band('lt', 'LONG');
    band('st', 'SHORT');

    if (c.length) {
      svg.append('path').datum(c).attr('class', 'lm-range')
        .attr('d', d3.area().curve(d3.curveMonotoneX).x((d) => x(d.t)).y0((d) => y(d.lo)).y1((d) => y(d.hi)));
      svg.append('path').datum(c).attr('class', 'lm-price')
        .attr('d', d3.line().curve(d3.curveMonotoneX).x((d) => x(d.t)).y((d) => y(d.cl)))
        .attr('data-source', 'candles').attr('data-field', 'close');
    }

    const cross = svg.append('line').attr('class', 'lm-cross').attr('y1', m.top).attr('y2', H - m.bottom).style('display', 'none');
    const dot = svg.append('circle').attr('class', 'lm-dot').attr('r', 4).style('fill', 'var(--color-fg)').style('display', 'none');
    const tip = lmTip(el);
    const bis = d3.bisector((d) => d.t).center;
    svg.append('rect').attr('x', m.left).attr('y', m.top).attr('width', W - m.left - m.right).attr('height', H - m.top - m.bottom).style('fill', 'transparent')
      .on('pointermove', (ev) => {
        if (!c.length) return;
        const d = c[bis(c, x.invert(d3.pointer(ev)[0]))];
        const hRow = hist[Math.max(0, d3.bisector((r) => r.t).right(hist, d.t) - 1)];
        cross.attr('x1', x(d.t)).attr('x2', x(d.t)).style('display', null);
        dot.attr('cx', x(d.t)).attr('cy', y(d.cl)).style('display', null);
        lmPlaceTip(el, tip, ev, [
          [`${lmHM(new Date(+d.t - 7.5 * 60e3))}–${lmHM(new Date(+d.t + 7.5 * 60e3))} UTC`, true],
          [`Close ${lmFmt.px(d.cl)} · high ${lmFmt.px(d.hi)} · low ${lmFmt.px(d.lo)}`],
          [`${d3.format('.1f')((d.lo - hRow.lt - step) / d.lo * 100)}% above the long cluster, ${d3.format('.1f')((hRow.st - d.hi) / d.hi * 100)}% below the short cluster`, true],
        ]);
      })
      .on('pointerleave', () => { tip.hidden = true; cross.style('display', 'none'); dot.style('display', 'none'); });
  });

  dash.draw('oiChart', (el) => {
    const hs = dash.data('history');
    if (hs.status !== 'ok' || !hs.data.length) { lmEmpty(el, hs); return; }
    const h = hs.data.map((r) => ({ t: lmTime(r.time_utc), L: +r.open_long_usd, S: +r.open_short_usd, n: +r.positions, mid: +r.mid }));
    const H = 240, m = { top: 10, right: 64, bottom: 28 };
    const { svg, W, left } = lmFrame(el, H, `Line chart of open long and short BTC position value on tracked Hyperliquid wallets from ${lmHM(h[0].t)} to ${lmHM(h[h.length - 1].t)} UTC.`);
    m.left = left;
    const x = d3.scaleUtc().domain(d3.extent(h, (d) => d.t)).range([m.left, W - m.right]);
    const lo = d3.min(h, (d) => Math.min(d.L, d.S)), hi = d3.max(h, (d) => Math.max(d.L, d.S));
    const pad = (hi - lo) * 0.15 || hi * 0.05;
    const y = d3.scaleLinear().domain([lo - pad, hi + pad]).nice().range([H - m.bottom, m.top]);
    const xt = Math.max(2, Math.floor((W - m.left - m.right) / 80));
    svg.append('g').attr('class', 'lm-grid').attr('transform', `translate(${m.left},0)`).call(d3.axisLeft(y).ticks(5).tickSize(-(W - m.left - m.right)).tickFormat(''));
    svg.append('g').attr('class', 'lm-axis').attr('transform', `translate(0,${H - m.bottom})`).call(d3.axisBottom(x).ticks(xt).tickFormat(lmHM));
    svg.append('g').attr('class', 'lm-axis').attr('transform', `translate(${m.left},0)`).call(d3.axisLeft(y).ticks(5).tickFormat(lmFmt.usd).tickSizeOuter(0));
    const series = [['S', 'SHORT', 'open_short_usd', 'Shorts'], ['L', 'LONG', 'open_long_usd', 'Longs']];
    for (const [k, side, field, name] of series) {
      svg.append('path').datum(h).attr('d', d3.line().x((d) => x(d.t)).y((d) => y(d[k])))
        .style('fill', 'none').style('stroke', lmColor[side]).style('stroke-width', 2)
        .attr('data-source', 'history').attr('data-field', field);
      const l = h[h.length - 1];
      svg.append('text').attr('class', 'lm-lbl').attr('x', W - m.right + 6).attr('y', y(l[k])).attr('dy', '0.35em').text(name);
    }
    const cross = svg.append('line').attr('class', 'lm-cross').attr('y1', m.top).attr('y2', H - m.bottom).style('display', 'none');
    const dots = series.map(([k, side]) => svg.append('circle').attr('class', 'lm-dot').attr('r', 4).style('fill', lmColor[side]).style('display', 'none'));
    const tip = lmTip(el);
    const bis = d3.bisector((d) => d.t).center;
    svg.append('rect').attr('x', m.left).attr('y', m.top).attr('width', W - m.left - m.right).attr('height', H - m.top - m.bottom).style('fill', 'transparent')
      .on('pointermove', (ev) => {
        const d = h[bis(h, x.invert(d3.pointer(ev)[0]))];
        cross.attr('x1', x(d.t)).attr('x2', x(d.t)).style('display', null);
        series.forEach(([k], i) => dots[i].attr('cx', x(d.t)).attr('cy', y(d[k])).style('display', null));
        lmPlaceTip(el, tip, ev, [
          [`About ${lmHM(d.t)} UTC · BTC ${lmFmt.px(d.mid)}`, true],
          [`Shorts ${lmFmt.usd(d.S)} · Longs ${lmFmt.usd(d.L)}`],
          [`${d3.format(',')(d.n)} positions tracked`, true],
        ]);
      })
      .on('pointerleave', () => { tip.hidden = true; cross.style('display', 'none'); dots.forEach((dt) => dt.style('display', 'none')); });
  });

  dash.draw('table', (tb) => {
    const src = dash.data('levels');
    tb.replaceChildren();
    if (src.status !== 'ok') {
      if (src.status === 'error') { const tr = tb.insertRow(); const td = tr.insertCell(); td.colSpan = 5; td.className = 'lm-err'; td.textContent = 'The level data failed to load.'; }
      return;
    }
    const rows = src.data.slice().sort((a, b) => +b.liq_usd - +a.liq_usd).slice(0, 10);
    for (const r of rows) {
      const tr = tb.insertRow();
      tr.dataset.key = `${encodeURIComponent(r.bucket_low)},${encodeURIComponent(r.side)}`;
      const cells = [
        `${lmFmt.px(+r.bucket_low)}–${lmFmt.px(+r.bucket_high)}`,
        r.side === 'LONG' ? 'Long' : 'Short',
        d3.format('$,.0f')(+r.liq_usd),
        r.wallets,
        lmFmt.pct(+r.dist_pct),
      ];
      cells.forEach((t, i) => { const td = tr.insertCell(); td.textContent = t; if (i >= 2) td.className = 'num'; });
    }
  });

// Candlestick / bar / line / area / baseline chart on a canvas, with full
// TradingView-style styling (chart type, candle/wick/border colors, background,
// grid, scale), plus entry/stop/target overlays, trade markers, Pine plots.
(function (global) {

  const DEFAULT_STYLE = {
    type: "candles",            // candles | hollow | heikin | bars | line | area | baseline
    upBody: "#2fd98f", dnBody: "#f26d78",
    upWick: "#2fd98f", dnWick: "#f26d78",
    upBorder: "#2fd98f", dnBorder: "#f26d78",
    borders: true, wicks: true,
    lineColor: "#2fd98f", lineWidth: 2,
    areaLine: "#2fd98f", areaTop: "rgba(47,217,143,0.26)", areaBot: "rgba(47,217,143,0.0)",
    baseValue: null,            // null = first visible close
    baseUp: "#2fd98f", baseUpFill: "rgba(47,217,143,0.16)",
    baseDn: "#f26d78", baseDnFill: "rgba(242,109,120,0.16)",
    bg: "#0b0e16",
    gridH: true, gridV: false, grid: "#1b2130",
    axisText: "#98a0b0",
    precision: 1,
    scale: "right"              // right | left
  };

  // Heikin-Ashi transform over the full series (so visible slice is correct).
  function heikin(src) {
    const out = [];
    let pO = null, pC = null;
    for (const c of src) {
      const haC = (c.o + c.h + c.l + c.c) / 4;
      const haO = pO == null ? (c.o + c.c) / 2 : (pO + pC) / 2;
      const haH = Math.max(c.h, haO, haC);
      const haL = Math.min(c.l, haO, haC);
      out.push({ t: c.t, o: haO, h: haH, l: haL, c: haC });
      pO = haO; pC = haC;
    }
    return out;
  }

  function draw(canvas, state) {
    const S = Object.assign({}, DEFAULT_STYLE, state.chartStyle || {});
    const dpr = global.devicePixelRatio || 1;
    const cssW = canvas.clientWidth || 800, cssH = canvas.clientHeight || 420;
    canvas.width = cssW * dpr; canvas.height = cssH * dpr;
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);
    ctx.fillStyle = S.bg; ctx.fillRect(0, 0, cssW, cssH);

    const rawCandles = state.candles || [];
    if (!rawCandles.length) return;
    const isHA = S.type === "heikin";
    const series = isHA ? heikin(rawCandles) : rawCandles;

    const left = S.scale === "left";
    const padL = left ? 62 : 8, padR = left ? 8 : 62, padT = 10, padB = 18;
    const w = cssW - padL - padR;
    const fullH = cssH - padT - padB;
    const fmt = v => v.toFixed(S.precision);

    const total = series.length;
    const vw = state.chartView || { count: 160, offset: 0 };
    const want = Math.max(20, Math.round(vw.count || 160));
    const rawOff = Math.round(vw.offset || 0);
    // Right-index model: the right-edge slot maps to global candle index rightIdx.
    // rawOff < 0 pushes rightIdx past the newest candle → empty "abyss" slots on
    // the right that you can scroll into, like TradingView.
    const N = want;                                 // window width in slots
    const rightIdx = (total - 1) - rawOff;          // global index at the right edge
    const vStart = Math.max(0, rightIdx - N + 1);
    const vEnd = Math.min(total, rightIdx + 1);
    const view = series.slice(vStart, vEnd);
    if (!view.length) return;
    const drawnStart = vStart - rightIdx + N - 1;   // slot index of view[0]
    canvas._view = { vStart, vEnd, N, total };
    let lo = Infinity, hi = -Infinity;
    for (const c of view) { lo = Math.min(lo, c.l); hi = Math.max(hi, c.h); }
    const pos = state.position;
    if (pos) {
      // only expand the y-range for entry/stop/target that sit reasonably near
      // the candles — a far or bogus level never stretches the chart off-screen
      const span = (hi - lo) || 1, pad = span * 1.5;
      for (const v of [pos.entry, pos.stop, pos.target]) {
        if (v != null && v >= lo - pad && v <= hi + pad) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
      }
    }

    // indicator plots: price overlays vs oscillators
    const plots = (state.indicators || []).map(pl => {
      const vv = pl.values.slice(vStart, vEnd);
      const nums = vv.filter(v => v != null);
      return nums.length ? Object.assign({}, pl, { vv, mn: Math.min(...nums), mx: Math.max(...nums) }) : null;
    }).filter(Boolean);
    const priceP = [], oscP = [];
    for (const pl of plots) {
      const osc = pl.mx <= 100.5 && pl.mn >= -0.5 && hi > 300;
      if (osc) oscP.push(pl); else { priceP.push(pl); lo = Math.min(lo, pl.mn); hi = Math.max(hi, pl.mx); }
    }
    if (hi <= lo) hi = lo + 1;
    // A nearly-flat view (one or two live bars) gets a sane vertical scale
    // relative to price, so a fresh bar isn't drawn filling the whole pane.
    const minSpan = Math.max(Math.abs(lo) * 2e-4, 0.5);
    if (hi - lo < minSpan) { const mid = (hi + lo) / 2; lo = mid - minSpan / 2; hi = mid + minSpan / 2; }
    const padv = (hi - lo) * 0.06; lo -= padv; hi += padv;

    const oscPaneH = 52;
    const hP = Math.max(120, fullH - oscP.length * oscPaneH);

    const x = i => padL + (drawnStart + i + 0.5) * (w / N);
    const y = p => padT + (hi - p) / (hi - lo) * hP;
    const cw = Math.max(1.5, (w / N) * 0.62);
    const t0 = view[0].t;
    const barMs = view.length > 1 ? (view[view.length - 1].t - t0) / (view.length - 1) : 60;
    const tx = t => padL + (drawnStart + (t - t0) / barMs + 0.5) * (w / N);
    canvas._map = { padL, padT, w, hP, lo, hi, t0, barMs, wN: w / N, drawnStart };

    // grid + price axis
    ctx.fillStyle = S.axisText;
    ctx.font = "11px ui-monospace, monospace"; ctx.textBaseline = "middle";
    const axisX = left ? padL - 6 : padL + w + 6;
    ctx.textAlign = left ? "right" : "left";
    for (let g = 0; g <= 4; g++) {
      const p = lo + (hi - lo) * g / 4, yy = y(p);
      if (S.gridH) { ctx.strokeStyle = S.grid; ctx.beginPath(); ctx.moveTo(padL, yy); ctx.lineTo(padL + w, yy); ctx.stroke(); }
      ctx.fillText(fmt(p), axisX, yy);
    }
    ctx.textAlign = "start";
    if (S.gridV) {
      ctx.strokeStyle = S.grid;
      const step = Math.max(1, Math.round(N / 8));
      for (let i = 0; i < N; i += step) { const cx = x(i); ctx.beginPath(); ctx.moveTo(cx, padT); ctx.lineTo(cx, padT + hP); ctx.stroke(); }
    }

    // ---- price series by type ----
    const closeLine = (strokeStyle, lw) => {
      ctx.strokeStyle = strokeStyle; ctx.lineWidth = lw || 2; ctx.lineJoin = "round";
      ctx.beginPath();
      for (let i = 0; i < view.length; i++) { const px = x(i), py = y(view[i].c); i ? ctx.lineTo(px, py) : ctx.moveTo(px, py); }
      ctx.stroke(); ctx.lineWidth = 1;
    };

    if (S.type === "line") {
      closeLine(S.lineColor, S.lineWidth);
    } else if (S.type === "area") {
      const grad = ctx.createLinearGradient(0, padT, 0, padT + hP);
      grad.addColorStop(0, S.areaTop); grad.addColorStop(1, S.areaBot);
      ctx.beginPath();
      for (let i = 0; i < view.length; i++) { const px = x(i), py = y(view[i].c); i ? ctx.lineTo(px, py) : ctx.moveTo(px, py); }
      ctx.lineTo(x(view.length - 1), padT + hP); ctx.lineTo(x(0), padT + hP); ctx.closePath();
      ctx.fillStyle = grad; ctx.fill();
      closeLine(S.areaLine, S.lineWidth);
    } else if (S.type === "baseline") {
      const base = S.baseValue != null ? S.baseValue : view[0].c, yb = y(base);
      // fill above / below the baseline, clipped to each side
      for (const side of ["up", "dn"]) {
        ctx.save(); ctx.beginPath();
        if (side === "up") ctx.rect(padL, padT, w, Math.max(0, yb - padT));
        else ctx.rect(padL, yb, w, Math.max(0, padT + hP - yb));
        ctx.clip();
        ctx.beginPath();
        for (let i = 0; i < view.length; i++) { const px = x(i), py = y(view[i].c); i ? ctx.lineTo(px, py) : ctx.moveTo(px, py); }
        ctx.lineTo(x(view.length - 1), yb); ctx.lineTo(x(0), yb); ctx.closePath();
        ctx.fillStyle = side === "up" ? S.baseUpFill : S.baseDnFill; ctx.fill();
        ctx.restore();
      }
      // line segments colored by which side of baseline each point sits
      ctx.lineWidth = S.lineWidth; ctx.lineJoin = "round";
      for (let i = 1; i < view.length; i++) {
        ctx.strokeStyle = view[i].c >= base ? S.baseUp : S.baseDn;
        ctx.beginPath(); ctx.moveTo(x(i - 1), y(view[i - 1].c)); ctx.lineTo(x(i), y(view[i].c)); ctx.stroke();
      }
      ctx.lineWidth = 1;
      ctx.strokeStyle = S.grid; ctx.setLineDash([4, 3]); ctx.beginPath(); ctx.moveTo(padL, yb); ctx.lineTo(padL + w, yb); ctx.stroke(); ctx.setLineDash([]);
    } else if (S.type === "bars") {
      const tick = Math.max(1.5, cw * 0.5);
      for (let i = 0; i < view.length; i++) {
        const c = view[i], up = c.c >= c.o, cx = x(i);
        ctx.strokeStyle = up ? S.upBody : S.dnBody; ctx.lineWidth = Math.max(1, cw * 0.28);
        ctx.beginPath(); ctx.moveTo(cx, y(c.h)); ctx.lineTo(cx, y(c.l)); ctx.stroke();
        ctx.beginPath(); ctx.moveTo(cx - tick, y(c.o)); ctx.lineTo(cx, y(c.o)); ctx.stroke();
        ctx.beginPath(); ctx.moveTo(cx, y(c.c)); ctx.lineTo(cx + tick, y(c.c)); ctx.stroke();
      }
      ctx.lineWidth = 1;
    } else {
      // candles + hollow candles (+ heikin uses candle drawing)
      const hollow = S.type === "hollow";
      for (let i = 0; i < view.length; i++) {
        const c = view[i], up = c.c >= c.o, cx = x(i);
        if (S.wicks) {
          ctx.strokeStyle = up ? S.upWick : S.dnWick; ctx.lineWidth = 1;
          ctx.beginPath(); ctx.moveTo(cx, y(c.h)); ctx.lineTo(cx, y(c.l)); ctx.stroke();
        }
        const yo = y(c.o), yc = y(c.c);
        const top = Math.min(yo, yc), bh = Math.max(1, Math.abs(yc - yo));
        const body = up ? S.upBody : S.dnBody, bord = up ? S.upBorder : S.dnBorder;
        if (hollow && up) {
          ctx.strokeStyle = S.borders ? bord : body; ctx.lineWidth = 1.2;
          ctx.strokeRect(cx - cw / 2, top, cw, bh);
        } else {
          ctx.fillStyle = body; ctx.fillRect(cx - cw / 2, top, cw, bh);
          if (S.borders) { ctx.strokeStyle = bord; ctx.lineWidth = 1; ctx.strokeRect(cx - cw / 2, top, cw, bh); }
        }
      }
      ctx.lineWidth = 1;
    }

    // price-pane indicator lines + legend
    ctx.lineWidth = 1.5;
    let legendX = padL + 4;
    for (const pl of priceP) {
      ctx.strokeStyle = pl.color; ctx.beginPath(); let started = false;
      for (let i = 0; i < pl.vv.length; i++) {
        const v = pl.vv[i]; if (v == null) { started = false; continue; }
        const px = x(i), py = y(v);
        if (!started) { ctx.moveTo(px, py); started = true; } else ctx.lineTo(px, py);
      }
      ctx.stroke();
      ctx.fillStyle = pl.color; ctx.textAlign = "left"; ctx.textBaseline = "top";
      ctx.fillText(pl.title, legendX, padT + 2); legendX += ctx.measureText(pl.title).width + 14;
    }
    ctx.lineWidth = 1; ctx.textBaseline = "middle";

    // oscillator sub-panes
    oscP.forEach((pl, k) => {
      const top = padT + hP + k * oscPaneH, paneH = oscPaneH - 10;
      const span = (pl.mx - pl.mn) || 1;
      const yo = v => top + (pl.mx - v) / span * paneH;
      ctx.strokeStyle = S.grid; ctx.beginPath(); ctx.moveTo(padL, top); ctx.lineTo(padL + w, top); ctx.stroke();
      if (pl.mx <= 100.5) {
        ctx.strokeStyle = S.grid; ctx.setLineDash([3, 3]);
        for (const lvl of [30, 70]) { if (lvl >= pl.mn && lvl <= pl.mx) { ctx.beginPath(); ctx.moveTo(padL, yo(lvl)); ctx.lineTo(padL + w, yo(lvl)); ctx.stroke(); } }
        ctx.setLineDash([]);
      }
      ctx.strokeStyle = pl.color; ctx.lineWidth = 1.5; ctx.beginPath(); let started = false;
      for (let i = 0; i < pl.vv.length; i++) {
        const v = pl.vv[i]; if (v == null) { started = false; continue; }
        const px = x(i), py = yo(v);
        if (!started) { ctx.moveTo(px, py); started = true; } else ctx.lineTo(px, py);
      }
      ctx.stroke(); ctx.lineWidth = 1;
      ctx.fillStyle = pl.color; ctx.textAlign = "left"; ctx.fillText(pl.title, padL + 4, top + 8);
    });
    ctx.textAlign = "start";

    // user drawings
    const drawings = state.drawings || [];
    for (let di = 0; di < drawings.length; di++) {
      const d = drawings[di], selected = di === state.selDraw;
      ctx.save();
      ctx.strokeStyle = d.color || "#e3b341"; ctx.fillStyle = d.color || "#e3b341"; ctx.lineWidth = selected ? 2.4 : 1.6;
      ctx.font = "11px ui-monospace, monospace";
      if (d.type === "hline") {
        ctx.beginPath(); ctx.moveTo(padL, y(d.a.price)); ctx.lineTo(padL + w, y(d.a.price)); ctx.stroke();
        ctx.fillText(fmt(d.a.price), padL + w + 6, y(d.a.price) + 3);
      } else if (d.type === "hray") {
        ctx.beginPath(); ctx.moveTo(tx(d.a.t), y(d.a.price)); ctx.lineTo(padL + w, y(d.a.price)); ctx.stroke();
      } else if (d.type === "vline") {
        ctx.beginPath(); ctx.moveTo(tx(d.a.t), padT); ctx.lineTo(tx(d.a.t), padT + hP); ctx.stroke();
      } else if (d.type === "text") {
        ctx.font = "13px 'Space Grotesk', sans-serif"; ctx.textBaseline = "bottom";
        ctx.fillText(d.text || "text", tx(d.a.t), y(d.a.price));
      } else if (d.type === "rect") {
        const x1 = tx(d.a.t), y1 = y(d.a.price), x2 = tx(d.b.t), y2 = y(d.b.price);
        ctx.globalAlpha = 0.12; ctx.fillRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
        ctx.globalAlpha = 1; ctx.strokeRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
      } else if (d.type === "ellipse") {
        const x1 = tx(d.a.t), y1 = y(d.a.price), x2 = tx(d.b.t), y2 = y(d.b.price);
        ctx.beginPath(); ctx.ellipse((x1 + x2) / 2, (y1 + y2) / 2, Math.abs(x2 - x1) / 2, Math.abs(y2 - y1) / 2, 0, 0, Math.PI * 2);
        ctx.globalAlpha = 0.1; ctx.fill(); ctx.globalAlpha = 1; ctx.stroke();
      } else if (d.type === "fib") {
        const levels = [0, 0.236, 0.382, 0.5, 0.618, 0.786, 1];
        const x1 = tx(d.a.t), x2 = tx(d.b.t), lo2 = Math.min(x1, x2), hi2 = Math.max(x1, x2);
        let prevY = null;
        ctx.setLineDash([]);
        for (const lv of levels) {
          const price = d.a.price + (d.b.price - d.a.price) * lv, yy = y(price);
          if (prevY !== null) { ctx.globalAlpha = 0.05; ctx.fillRect(lo2, Math.min(prevY, yy), hi2 - lo2, Math.abs(yy - prevY)); ctx.globalAlpha = 1; }
          prevY = yy;
          ctx.beginPath(); ctx.moveTo(lo2, yy); ctx.lineTo(hi2, yy); ctx.stroke();
          ctx.fillText(lv.toFixed(3) + "  " + fmt(price), hi2 + 6, yy + 3);
        }
      } else if (d.type === "measure") {
        const x1 = tx(d.a.t), y1 = y(d.a.price), x2 = tx(d.b.t), y2 = y(d.b.price);
        ctx.globalAlpha = 0.1; ctx.fillStyle = d.b.price >= d.a.price ? "#2fd98f" : "#f26d78";
        ctx.fillRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1)); ctx.globalAlpha = 1;
        ctx.strokeStyle = d.b.price >= d.a.price ? "#2fd98f" : "#f26d78";
        ctx.strokeRect(Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1), Math.abs(y2 - y1));
        const dp = d.b.price - d.a.price, pct = d.a.price ? dp / d.a.price * 100 : 0;
        const bars = Math.abs(Math.round((d.b.t - d.a.t) / (barMs || 60)));
        ctx.fillStyle = "#eef1f6"; ctx.font = "11px ui-monospace, monospace"; ctx.textAlign = "center";
        ctx.fillText(`${dp >= 0 ? "+" : ""}${fmt(dp)} (${pct.toFixed(2)}%) · ${bars} bars`, (x1 + x2) / 2, Math.min(y1, y2) - 6);
        ctx.textAlign = "start";
      } else if (d.type === "long" || d.type === "short") {
        // position box: entry (a) → target (b.price); stop mirrored for a 1:1 default
        const entry = d.a.price, target = d.b.price, delta = target - entry, stop = entry - delta;
        const xL = Math.min(tx(d.a.t), tx(d.b.t)), xR = Math.max(tx(d.a.t), tx(d.b.t)), bw = Math.max(8, xR - xL);
        const yE = y(entry), yT = y(target), yS = y(stop);
        ctx.globalAlpha = 0.14; ctx.fillStyle = "#2fd98f"; ctx.fillRect(xL, Math.min(yE, yT), bw, Math.abs(yT - yE));
        ctx.fillStyle = "#f26d78"; ctx.fillRect(xL, Math.min(yE, yS), bw, Math.abs(yS - yE)); ctx.globalAlpha = 1;
        ctx.strokeStyle = "#2fd98f"; ctx.strokeRect(xL, Math.min(yE, yT), bw, Math.abs(yT - yE));
        ctx.strokeStyle = "#f26d78"; ctx.strokeRect(xL, Math.min(yE, yS), bw, Math.abs(yS - yE));
        ctx.strokeStyle = d.color || "#eef1f6"; ctx.lineWidth = 1.3;
        ctx.beginPath(); ctx.moveTo(xL, yE); ctx.lineTo(xR, yE); ctx.stroke();
        const pct = entry ? Math.abs(delta) / entry * 100 : 0;
        ctx.fillStyle = "#eef1f6"; ctx.font = "600 10px 'Space Mono', ui-monospace, monospace"; ctx.textAlign = "left";
        ctx.fillText(`${d.type === "long" ? "LONG" : "SHORT"}  RR 1.0  ${pct.toFixed(2)}%`, xL + 4, Math.min(yE, yT) - 5);
        ctx.textAlign = "start";
      } else if (d.type === "brush") {
        const pts = d.pts || []; ctx.beginPath();
        pts.forEach((pt, i) => { const px = tx(pt.t), py = y(pt.price); i ? ctx.lineTo(px, py) : ctx.moveTo(px, py); });
        ctx.stroke();
      } else {
        let x1 = tx(d.a.t), y1 = y(d.a.price), x2 = tx(d.b.t), y2 = y(d.b.price);
        const dx = x2 - x1, dy = y2 - y1;
        if (d.type === "ray" && Math.abs(dx) > 1e-6) { const k = (padL + w - x1) / dx; if (k > 1) { x2 = padL + w; y2 = y1 + dy * k; } }
        if (d.type === "extended" && Math.abs(dx) > 1e-6) {
          const kr = (padL + w - x1) / dx, kl = (padL - x1) / dx;
          x2 = padL + w; y2 = y1 + dy * kr; x1 = padL; y1 = (tx(d.a.t) - padL) ? y(d.a.price) + dy * kl : y1;
          x1 = padL; y1 = y(d.a.price) + dy * kl;
        }
        ctx.beginPath(); ctx.moveTo(x1, y1); ctx.lineTo(x2, y2); ctx.stroke();
        if (d.type === "arrow") {
          const ang = Math.atan2(y2 - y1, x2 - x1), hl = 11;
          ctx.beginPath(); ctx.moveTo(x2, y2);
          ctx.lineTo(x2 - hl * Math.cos(ang - 0.4), y2 - hl * Math.sin(ang - 0.4));
          ctx.moveTo(x2, y2);
          ctx.lineTo(x2 - hl * Math.cos(ang + 0.4), y2 - hl * Math.sin(ang + 0.4));
          ctx.stroke();
        }
      }
      // selection handles — draggable squares on the anchors (tagged for reshape)
      if (selected) {
        const pts = [];   // [x, y, which]
        if (d.type === "hline") { pts.push([padL + 8, y(d.a.price), "a"], [padL + w - 8, y(d.a.price), "a"]); }
        else if (d.type === "vline") { pts.push([tx(d.a.t), padT + 8, "a"], [tx(d.a.t), padT + hP - 8, "a"]); }
        else if (d.type === "text" || d.type === "hray") { pts.push([tx(d.a.t), y(d.a.price), "a"]); }
        else if (d.type === "brush") { const q = d.pts || []; if (q.length) { pts.push([tx(q[0].t), y(q[0].price), null], [tx(q[q.length - 1].t), y(q[q.length - 1].price), null]); } }
        else if (d.a) { pts.push([tx(d.a.t), y(d.a.price), "a"]); if (d.b) pts.push([tx(d.b.t), y(d.b.price), "b"]); }
        ctx.setLineDash([]); ctx.fillStyle = "#eef1f6"; ctx.strokeStyle = d.color || "#7c8cff"; ctx.lineWidth = 1.5;
        for (const [hx, hy] of pts) { ctx.fillRect(hx - 3.5, hy - 3.5, 7, 7); ctx.strokeRect(hx - 3.5, hy - 3.5, 7, 7); }
        canvas._drawHandles = pts.filter(p => p[2]).map(([hx, hy, which]) => ({ x: hx, y: hy, which }));
        // anchor for the floating edit popup: the top-most handle
        const ax = pts.length ? pts[0][0] : padL + 20, ay = pts.length ? Math.min(...pts.map(p => p[1])) : padT + 20;
        canvas._drawAnchor = { x: ax, y: ay };
      }
      ctx.restore();
    }
    if (!drawings.some((_, i) => i === state.selDraw)) { canvas._drawHandles = null; canvas._drawAnchor = null; }

    function hline(p, color, dash, label) {
      ctx.save();
      ctx.strokeStyle = color; ctx.setLineDash(dash || []);
      ctx.beginPath(); ctx.moveTo(padL, y(p)); ctx.lineTo(padL + w, y(p)); ctx.stroke();
      ctx.setLineDash([]);
      if (label) { ctx.fillStyle = color; ctx.textAlign = "left"; ctx.fillText(label, padL + 4, y(p) - 7); ctx.textAlign = "start"; }
      ctx.restore();
    }

    canvas._orderLines = [];
    if (pos) {
      const p = pos;
      const yE = y(p.entry);
      // shaded risk / reward zones
      if (p.stop != null) { const yS = y(p.stop); ctx.fillStyle = "rgba(242,109,120,0.09)"; ctx.fillRect(padL, Math.min(yE, yS), w, Math.abs(yS - yE)); }
      if (p.target != null) { const yT = y(p.target); ctx.fillStyle = "rgba(47,217,143,0.09)"; ctx.fillRect(padL, Math.min(yE, yT), w, Math.abs(yT - yE)); }
      const sgn = v => (v >= 0 ? "+" : "\u2212") + "$" + Math.abs(Math.round(v)).toLocaleString();
      const rr = (x0, y0, ww, hh, r) => { ctx.beginPath(); if (ctx.roundRect) ctx.roundRect(x0, y0, ww, hh, r); else ctx.rect(x0, y0, ww, hh); };
      let entryLeft = padL + w - 8;   // left edge of the entry pill, set when it draws
      const orderLine = (price, color, ink, kind) => {
        const yy = y(price);
        ctx.save();
        ctx.strokeStyle = color; ctx.lineWidth = 1.3; ctx.setLineDash(kind === "entry" ? [] : [7, 4]);
        ctx.beginPath(); ctx.moveTo(padL, yy); ctx.lineTo(padL + w, yy); ctx.stroke(); ctx.setLineDash([]);
        const pnl = p.side === "long" ? (price - p.entry) * p.size : (p.entry - price) * p.size;
        const txt = kind === "entry"
          ? `${p.side === "long" ? "\u25B2" : "\u25BC"} ${p.size}  ${sgn(p.open_pnl)}`
          : `${p.size}  ${sgn(pnl)}`;
        ctx.font = "600 11px 'Space Mono', ui-monospace, monospace";
        const padx = 9, h = 19, cw = 17, tw = ctx.measureText(txt).width, pw = padx * 2 + tw + cw;
        const px0 = padL + w - pw - 8, py0 = yy - h / 2;
        if (kind === "entry") entryLeft = px0;
        ctx.fillStyle = color; rr(px0, py0, pw, h, 5); ctx.fill();
        ctx.fillStyle = ink; ctx.textBaseline = "middle"; ctx.textAlign = "left";
        ctx.fillText(txt, px0 + padx, yy + 0.5);
        ctx.globalAlpha = 0.22; ctx.fillStyle = "#000"; rr(px0 + pw - cw, py0, cw, h, 5); ctx.fill(); ctx.globalAlpha = 1;
        ctx.fillStyle = ink; ctx.textAlign = "center"; ctx.fillText("\u2715", px0 + pw - cw / 2, yy + 0.5);
        ctx.textBaseline = "alphabetic"; ctx.textAlign = "start"; ctx.restore();
        canvas._orderLines.push({ kind, price, y: yy, pill: { x: px0, y: py0, w: pw - cw, h }, close: { x: px0 + pw - cw, y: py0, w: cw, h } });
      };
      // "+ TP" / "+ SL" tabs: stacked vertically just LEFT of the entry pnl pill
      // (TP above the line, SL below) — right-aligned to the pill, never touching
      // it or each other. dy offsets them above/below the entry y.
      const addTab = (label, kind, dy) => {
        ctx.save();
        ctx.font = "600 10px 'Space Mono', ui-monospace, monospace";
        const h = 16, padx = 8, tw = ctx.measureText(label).width, bw = padx * 2 + tw;
        const bx = entryLeft - 8 - bw, by = yE + dy - h / 2;
        ctx.fillStyle = kind === "addtarget" ? "#2fd98f" : "#f26d78";
        rr(bx, by, bw, h, 5); ctx.fill();
        ctx.fillStyle = kind === "addtarget" ? "#06231a" : "#2a0d10";
        ctx.textBaseline = "middle"; ctx.textAlign = "center";
        ctx.fillText(label, bx + bw / 2, by + h / 2 + 0.5);
        ctx.textBaseline = "alphabetic"; ctx.textAlign = "start"; ctx.restore();
        canvas._orderLines.push({ kind, price: p.entry, y: by + h / 2, pill: { x: bx, y: by, w: bw, h }, close: { x: 0, y: 0, w: 0, h: 0 } });
      };
      if (p.target != null) orderLine(p.target, "#2fd98f", "#06231a", "target");
      // entry line is green in profit, red in loss (per request)
      const up = (p.open_pnl || 0) >= 0;
      orderLine(p.entry, up ? "#2fd98f" : "#f26d78", up ? "#06231a" : "#2a0d10", "entry");
      if (p.stop != null) orderLine(p.stop, "#f26d78", "#2a0d10", "stop");
      // stacked left of the pill: TP a touch above the line, SL a touch below
      if (p.target == null) addTab("+ TP", "addtarget", -11);
      if (p.stop == null) addTab("+ SL", "addstop", 11);
    }

    // candle-close countdown — a single fixed chip on the price scale (right axis),
    // aligned to the live price, like TradingView
    if (state.live && state.countdown && view.length) {
      const lastC = view[view.length - 1].c, cyy = Math.max(padT + 9, Math.min(y(lastC), padT + hP - 9));
      ctx.save();
      ctx.font = "600 10px 'Space Mono', ui-monospace, monospace";
      const label = state.countdown, hh = 18, gx = padL + w + 1, gw = Math.max(0, cssW - (padL + w) - 2);
      ctx.fillStyle = "#1d2433"; ctx.strokeStyle = "#7c8cff"; ctx.lineWidth = 1;
      if (ctx.roundRect) { ctx.beginPath(); ctx.roundRect(gx, cyy - hh / 2, gw, hh, 3); ctx.fill(); ctx.stroke(); }
      else { ctx.fillRect(gx, cyy - hh / 2, gw, hh); }
      ctx.fillStyle = "#c7cede"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.fillText(label, gx + gw / 2, cyy + 0.5);
      ctx.textAlign = "start"; ctx.textBaseline = "alphabetic"; ctx.restore();
    }

    // crosshair (hover) — dashed guides + price tag on the axis
    const hv = state.hover;
    if (hv && hv.x >= padL && hv.x <= padL + w && hv.y >= padT && hv.y <= padT + hP) {
      ctx.save();
      ctx.strokeStyle = S.axisText; ctx.globalAlpha = 0.5; ctx.setLineDash([4, 4]); ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(hv.x, padT); ctx.lineTo(hv.x, padT + hP); ctx.stroke();
      ctx.beginPath(); ctx.moveTo(padL, hv.y); ctx.lineTo(padL + w, hv.y); ctx.stroke();
      ctx.restore();
      const price = hi - (hv.y - padT) / hP * (hi - lo);
      const label = fmt(price), tw = ctx.measureText(label).width + 12;
      const tagX = left ? padL - tw - 2 : padL + w + 2;
      ctx.fillStyle = S.axisText; ctx.fillRect(tagX, hv.y - 9, tw, 18);
      ctx.fillStyle = S.bg; ctx.textBaseline = "middle"; ctx.textAlign = "center";
      ctx.font = "11px ui-monospace, monospace"; ctx.fillText(label, tagX + tw / 2, hv.y);
      ctx.textAlign = "start";
    }
  }

  global.DryRunChart = { draw, DEFAULT_STYLE };
})(window);

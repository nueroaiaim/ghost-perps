// Dry Run controller. The engine lives server-side; this draws and dispatches.
(function () {
  const $ = s => document.querySelector(s);
  const $$ = s => [...document.querySelectorAll(s)];
  const money = n => (n < 0 ? "-$" : "$") + Math.abs(n).toLocaleString(undefined, { maximumFractionDigits: 2 });
  const cls = n => n > 0 ? "up" : (n < 0 ? "down" : "");
  async function api(path, method = "GET", body, raw) {
    const opt = { method };
    if (raw) opt.body = raw;
    else if (body !== undefined) { opt.headers = { "Content-Type": "application/json" }; opt.body = JSON.stringify(body); }
    const r = await fetch(path, opt);
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || ("HTTP " + r.status));
    return j;
  }

  const SETUPS = ["IFVG", "Sweep", "SMT", "HTF gap", "NWOG", "Data candle", "Breakout", "Continuation"];
  const MISTAKES = ["Early", "Chased", "Moved stop", "Oversized", "Revenge", "No confluence", "FOMO"];
  const GRADES = ["A", "B", "C", "D", "F"];

  let state = null, side = "long", gateMode = "live", playTimer = null, playbooks = [], liveTimer = null, liveES = null;
  const fmtPx = n => (+n).toLocaleString(undefined, { maximumFractionDigits: 6 });
  // Live updates stream over Server-Sent Events (one connection, true tick cadence);
  // if EventSource is missing or errors we fall back to 400ms polling.
  function startPoll() { if (!liveTimer) liveTimer = setInterval(refreshState, 400); }
  function manageLive() {
    if (state && state.live) {
      if (liveES || liveTimer) return;
      if (typeof EventSource === "undefined") { startPoll(); return; }
      try {
        liveES = new EventSource("/api/events");
        liveES.onmessage = ev => {
          if (draggingOrder || panning || movingDraw || reshaping || drawStart) return;  // don't fight the user mid-interaction
          try { applyLive(JSON.parse(ev.data)); } catch (e) {}
        };
        liveES.onerror = () => { if (liveES) { liveES.close(); liveES = null; } startPoll(); };
      } catch (e) { startPoll(); }
    } else { stopLive(); }
  }
  function stopLive() {
    if (liveTimer) { clearInterval(liveTimer); liveTimer = null; }
    if (liveES) { liveES.close(); liveES = null; }
  }
  let calMonth = null; // Date set to first of month
  let presetList = [], yearN = null;

  function presetOptions(selected) {
    const groups = {};
    presetList.forEach(p => { (groups[p.group || ""] = groups[p.group || ""] || []).push(p); });
    let html = "";
    for (const g in groups) {
      const inner = groups[g].map(p => `<option value="${p.id}"${p.id === selected ? " selected" : ""}>${p.label}</option>`).join("");
      html += g ? `<optgroup label="${g}">${inner}</optgroup>` : inner;
    }
    return html;
  }

  // ---------- login ----------
  function enterSetup() { const l = $("#login"); l.classList.add("leaving"); setTimeout(() => { l.style.display = "none"; l.classList.remove("leaving"); $("#gate").style.display = "flex"; }, 360); }
  const lf = $("#loginForm");
  if (lf) lf.onsubmit = e => { e.preventDefault(); enterSetup(); };
  if ($("#loginDemo")) $("#loginDemo").onclick = enterSetup;

  // ---------- gateway (live only) ----------
  $("#gatePreset").onchange = e => $("#gateCustom").style.display = e.target.value === "custom" ? "block" : "none";

  function customRules() {
    return {
      start_equity: +$("#cStart").value, max_loss: +$("#cMax").value,
      profit_target: +$("#cTarget").value || null,
      daily_loss: $("#cDaily").value ? +$("#cDaily").value : null,
      trailing: $("#cTrailing").checked,
    };
  }

  $("#gateStart").onclick = async () => {
    try {
      const k = $("#gateKey").value.trim();
      if (k) await api("/api/key", "POST", { key: k });
      const preset = $("#gatePreset").value;
      const payload = { market: $("#gateMarket").value, mode: "live", timeframe: $("#gateTf").value, preset };
      if (preset === "custom") payload.rules = customRules();
      state = await api("/api/session", "POST", payload);
      const g = $("#gate"); g.classList.add("leaving");
      setTimeout(() => { g.style.display = "none"; g.classList.remove("leaving"); $("#app").classList.add("on"); renderDesk(); }, 360);
      $("#railFoot").textContent = "live paper trading";
    } catch (e) { alert(e.message); }
  };

  if ($("#gateTestBtn")) $("#gateTestBtn").onclick = async () => {
    const out = $("#gateTestOut");
    out.style.display = "block"; out.textContent = "Testing…";
    try {
      const k = $("#gateKey").value.trim();
      if (k) await api("/api/key", "POST", { key: k });
      const r = await api("/api/live/test", "POST", { market: $("#gateMarket").value });
      const lines = [];
      lines.push(r.ok ? "✓ Connected and matched your market." : "✗ Couldn't match the market — details below.");
      lines.push("host: " + (r.host || "?"));
      if (r.error) lines.push("error: " + r.error);
      if (r.markets_count != null) lines.push("markets returned: " + r.markets_count);
      if (r.top_level_keys) lines.push("top-level keys: " + JSON.stringify(r.top_level_keys));
      if (r.sample_keys) lines.push("market fields: " + JSON.stringify(r.sample_keys));
      if (r.sample) lines.push("sample market: " + JSON.stringify(r.sample));
      if (r.resolved) lines.push("resolved: " + JSON.stringify(r.resolved));
      if (r.resolve_error) lines.push("resolve error: " + r.resolve_error);
      out.textContent = lines.join("\n");
    } catch (e) { out.textContent = "✗ " + e.message; }
  };

  if ($("#gateDiagBtn")) $("#gateDiagBtn").onclick = async () => {
    const out = $("#gateTestOut");
    out.style.display = "block"; out.textContent = "Checking history endpoints…";
    try {
      const k = $("#gateKey").value.trim();
      if (k) await api("/api/key", "POST", { key: k });
      const r = await api("/api/live/diagnose", "POST",
        { market: $("#gateMarket").value, interval: "1m" });
      const lines = [];
      lines.push(r.chosen
        ? `✓ History available — ${r.bars_loaded} bars from ${r.chosen}`
        : "✗ No REST history endpoint returned candles (live will still stream fresh bars).");
      lines.push(`${r.market} · ${r.interval} · symbol ${r.coin || "?"}`);
      lines.push("");
      lines.push("endpoints tried:");
      (r.endpoints || []).forEach(e => {
        lines.push(e.ok ? `  ✓ ${e.path} — ${e.bars} bars`
                        : `  ✗ ${e.path} — ${e.err}`);
      });
      if (r.ws_note) { lines.push(""); lines.push(r.ws_note); }
      out.textContent = lines.join("\n");
    } catch (e) { out.textContent = "✗ " + e.message; }
  };

  // ---------- nav ----------
  $$(".navitem").forEach(n => n.onclick = () => {
    $$(".navitem").forEach(x => x.classList.remove("on"));
    n.classList.add("on");
    const v = n.dataset.view;
    $$(".view").forEach(x => x.classList.toggle("on", x.id === "view-" + v));
    if (v === "calendar") loadCalendar();
    if (v === "journal") loadJournal();
    if (v === "analytics") loadAnalytics();
    if (v === "playbooks") loadPlaybooks();
    if (v === "account") renderAccount();
    if (v === "year") loadYear();
    if (v === "bots") loadBots();
    if (v === "comps") loadComps();
  });

  // ---------- competitions (demo page + optional hosted embed) ----------
  function compsUrl() { try { return localStorage.getItem("gp_comps_url") || ""; } catch (e) { return ""; } }
  let compsTimer = null;
  function loadComps(force) {
    const url = compsUrl(), frame = $("#compsFrame"), setup = $("#compsSetup"), demo = $("#compsDemo");
    if (url) {
      if (force || frame.getAttribute("src") !== url) frame.setAttribute("src", url);
      frame.style.display = "block"; setup.style.display = "none"; if (demo) demo.style.display = "none";
      $("#compsUrl").value = url;
    } else {
      frame.style.display = "none"; setup.style.display = "none";
      if (demo) { demo.style.display = "block"; renderCompsDemo(); }
    }
  }
  // end of today's NY session as the comp deadline (demo)
  function compEnd() { const d = new Date(); d.setHours(23, 0, 0, 0); if (d < new Date()) d.setDate(d.getDate() + 1); return d; }
  const COMP_END = compEnd();
  function renderCompsDemo() {
    const demo = $("#compsDemo"); if (!demo) return;
    const board = [
      ["phantom_fx", 18.4, 23], ["ghost_01", 12.1, 17], ["perp_king", 9.7, 41],
      ["nas_sniper", 6.3, 12], ["dca_daniel", 4.2, 8], ["you", 2.1, 5],
    ];
    const rows = board.map((r, i) => `<tr class="${r[0] === 'you' ? 'me' : ''}">
      <td class="r num ${i === 0 ? 'gold' : 'dim'}">#${i + 1}</td>
      <td>${r[0]}${r[0] === 'you' ? ' <span class="you-tag">you</span>' : ''}</td>
      <td class="r num up">+${r[1].toFixed(1)}%</td>
      <td class="r num dim">${r[2]}</td></tr>`).join("");
    demo.innerHTML = `
      <div class="comp-note">Demo preview — this is what your hosted competitions look like. Connect your deployed app to go live.</div>
      <div class="comp-grid">
        <div class="panel comp-feat">
          <div class="comp-feat-top">
            <div><span class="comp-live"><span class="live-dot"></span>LIVE</span>
              <h3>NAS100 Daily Sprint</h3>
              <span class="comp-sub">Free entry · one account per trader · manual or bot</span></div>
            <div class="comp-prize"><span class="cap">Prize</span><span class="comp-prize-v">$50 MFP credit</span></div>
          </div>
          <div class="comp-meta">
            <div><span class="cap">Ends in</span><span class="num comp-clock" id="compClock">—</span></div>
            <div><span class="cap">Entrants</span><span class="num">106</span></div>
            <div><span class="cap">Your rank</span><span class="num gold">#6</span></div>
          </div>
          <button class="btn gold comp-join">Join competition</button>
        </div>
        <div class="panel comp-lb">
          <div class="comp-lb-head">Leaderboard <span class="dim">· top traders</span></div>
          <table class="pd-table comp-lb-table"><thead><tr>
            <th class="r">#</th><th>Trader</th><th class="r">Return</th><th class="r">Trades</th></tr></thead>
            <tbody>${rows}</tbody></table>
        </div>
      </div>
      <div class="comp-cards">
        <div class="panel comp-card"><span class="comp-chip live">Live</span><h4>NAS100 Daily Sprint</h4><span class="dim">Ends today · $50</span></div>
        <div class="panel comp-card"><span class="comp-chip up">Upcoming</span><h4>Weekend Gauntlet</h4><span class="dim">Sat 00:00 · $100</span></div>
        <div class="panel comp-card"><span class="comp-chip dim">Ended</span><h4>BTC Blitz</h4><span class="dim">Won by phantom_fx · +22.6%</span></div>
      </div>`;
    if (compsTimer) clearInterval(compsTimer);
    const tick = () => {
      const el = $("#compClock"); if (!el) { clearInterval(compsTimer); return; }
      let s = Math.max(0, Math.floor((COMP_END - new Date()) / 1000));
      const h = String(Math.floor(s / 3600)).padStart(2, "0"); s %= 3600;
      const m = String(Math.floor(s / 60)).padStart(2, "0"); const ss = String(s % 60).padStart(2, "0");
      el.textContent = `${h}:${m}:${ss}`;
    };
    tick(); compsTimer = setInterval(tick, 1000);
  }
  function saveCompsUrl() {
    let u = ($("#compsUrl").value || "").trim();
    if (u && !/^https?:\/\//i.test(u)) u = "https://" + u;
    if (!u) { alert("Paste your competitions URL first."); return; }
    try { localStorage.setItem("gp_comps_url", u); } catch (e) {}
    loadComps(true);
  }
  if ($("#compsSave")) $("#compsSave").onclick = saveCompsUrl;
  if ($("#compsSetBtn")) $("#compsSetBtn").onclick = () => { $("#compsSetup").style.display = "block"; $("#compsFrame").style.display = "none"; $("#compsDemo").style.display = "none"; };
  if ($("#compsOpenExt")) $("#compsOpenExt").onclick = () => { const u = compsUrl(); if (u) window.open(u, "_blank"); else alert("Connect your hosted competitions app first (top-right)."); };

  // header clock (UTC)
  function tickClock() { const el = $("#hdrClock"); if (!el) return; el.textContent = new Date().toISOString().slice(11, 19) + " UTC"; }
  setInterval(tickClock, 1000); tickClock();

  // ---------- desk: MFP-style order ticket ----------
  function stopPlay() {}  // live-only: no scrubbing/play (kept for callers)
  function curPrice() {
    if (state && state.last_price != null) return state.last_price;
    return state && state.candles && state.candles.length ? state.candles[state.candles.length - 1].c : null;
  }
  function precision() { return state && state.chartStyle ? state.chartStyle.precision : 1; }
  function setSide(sd) {
    side = sd;
    $("#sideLong").classList.toggle("on", sd === "long");
    $("#sideShort").classList.toggle("on", sd === "short");
    const b = $("#submitOrder");
    b.classList.toggle("long", sd === "long"); b.classList.toggle("short", sd === "short");
    updateSubmitLabel();
    updateEst();
  }
  $("#sideLong").onclick = () => setSide("long");
  $("#sideShort").onclick = () => setSide("short");
  $("#tpslToggle").onchange = e => { $("#tpslFields").style.display = e.target.checked ? "block" : "none"; updateEst(); };
  $("#sizePct").oninput = e => { const mx = state && state.max_size ? state.max_size : 0; if (mx) $("#size").value = +(mx * e.target.value / 100).toFixed(3); updateEst(); };
  $$("#quickSize button").forEach(b => b.onclick = () => {
    const mx = state && state.max_size ? state.max_size : 0;
    if (mx) { $("#size").value = +(mx * (+b.dataset.q) / 100).toFixed(3); $("#sizePct").value = +b.dataset.q; }
    updateEst();
  });
  ["size", "stop", "target"].forEach(id => { const e = $("#" + id); if (e) e.oninput = updateEst; });

  // ---- order type (market / limit / stop / stop-limit) ----
  let orderType = "market";
  function updateSubmitLabel() {
    const b = $("#submitOrder"); if (!b) return;
    const verb = side === "long" ? "Buy / Long" : "Sell / Short";
    b.textContent = orderType === "market"
      ? verb + " " + (state ? state.market : "")
      : "Place " + (orderType === "stop_limit" ? "stop-limit" : orderType) + " " + (side === "long" ? "buy" : "sell");
  }
  function setOrderType(ot) {
    orderType = ot;
    $$("#ordTypes button").forEach(b => b.classList.toggle("on", b.dataset.ot === ot));
    const isMkt = ot === "market";
    $("#trigFields").style.display = isMkt ? "none" : "block";
    $("#limitWrap").style.display = ot === "stop_limit" ? "block" : "none";
    $("#trigLabel").textContent = ot === "stop" ? "Stop price"
      : ot === "stop_limit" ? "Stop (trigger) price" : "Limit price";
    $("#otSub").textContent = ot === "stop_limit" ? "stop-limit" : ot;
    updateSubmitLabel();
  }
  $$("#ordTypes button").forEach(b => b.onclick = () => setOrderType(b.dataset.ot));

  // ---- leverage (slider) ----
  $("#levSlider").oninput = () => { $("#levVal").textContent = $("#levSlider").value + "×"; };
  $("#levSlider").onchange = async () => {
    try { state = (await api("/api/leverage", "POST", { leverage: +$("#levSlider").value })).state; renderDesk(); }
    catch (e) { alert(e.message); }
  };

  function updateEst() {
    if (!state) return;
    const entry = curPrice(), p = precision();
    if (entry != null) { $("#markPx").textContent = entry.toFixed(p); $("#estEntry").textContent = entry.toFixed(p); }
    const size = +$("#size").value || 0, a = state.account || {};
    let liq = "—";
    if (entry != null && size > 0 && a.room_to_floor) {
      const move = a.room_to_floor / size;           // $ to floor / size (pv≈1 for perps/index)
      liq = (side === "long" ? entry - move : entry + move).toFixed(p);
    }
    $("#estLiq").textContent = liq;
    const stop = +$("#stop").value;
    if ($("#tpslToggle").checked && stop && size && entry != null)
      $("#riskPreview").innerHTML = `risk <span class="num">${money(Math.abs(entry - stop) * size)}</span> at stop`;
    else $("#riskPreview").textContent = "";
    // risk / reward · margin · risk% panel
    const lev = (state.leverage || state.max_leverage || 40);
    const margin = (entry != null && size > 0) ? (entry * size) / lev : 0;
    if ($("#rpMargin")) $("#rpMargin").textContent = margin ? money(margin) : "—";
    const tgt = +$("#target").value;
    if ($("#tpslToggle").checked && stop && entry != null && size > 0) {
      const risk = Math.abs(entry - stop) * size;
      if ($("#rpRisk")) $("#rpRisk").textContent = a.equity ? (risk / a.equity * 100).toFixed(2) + "%" : "—";
      if ($("#rpRR")) $("#rpRR").textContent = tgt ? ("1 : " + (Math.abs(tgt - entry) / Math.abs(entry - stop)).toFixed(2)) : "—";
    } else {
      if ($("#rpRisk")) $("#rpRisk").textContent = "—";
      if ($("#rpRR")) $("#rpRR").textContent = "—";
    }
  }
  async function submitOrder() {
    const size = +$("#size").value;
    if (!size) { alert("Enter a size."); $("#size").focus(); return; }
    const body = { side, size };
    if ($("#tpslToggle").checked) { const s = +$("#stop").value, t = +$("#target").value; if (s) body.stop = s; if (t) body.target = t; }
    try {
      if (orderType === "market") {
        state = (await api("/api/open", "POST", body)).state;
      } else {
        const price = +$("#trigPrice").value;
        if (!price) { alert("Enter a trigger price."); $("#trigPrice").focus(); return; }
        body.type = orderType; body.price = price;
        if (orderType === "stop_limit") {
          const lp = +$("#limitPrice").value;
          if (!lp) { alert("Enter a limit price."); $("#limitPrice").focus(); return; }
          body.limit_price = lp;
        }
        state = (await api("/api/order/pending", "POST", body)).state;
      }
      renderDesk();
    } catch (e) { alert(e.message); }
  }
  async function cancelPending(id) {
    try { state = (await api("/api/order/cancel", "POST", { id })).state; renderDesk(); }
    catch (e) { alert(e.message); }
  }
  $("#submitOrder").onclick = submitOrder;
  $("#setStopBtn").onclick = async () => {
    try {
      const s = +$("#newStop").value, t = +$("#newTarget").value;
      if (s) state = (await api("/api/move_stop", "POST", { stop: s })).state;
      if (t || t === 0) state = (await api("/api/set_target", "POST", { target: t || null })).state;
      renderDesk();
    } catch (e) { alert(e.message); }
  };

  // ---------- deskhead menus: asset switch + account ----------
  const ASSET_GROUPS = [["Index", ["NAS100", "NQ", "ES"]], ["Crypto perps", ["BTC", "ETH", "SOL", "HYPE", "BNB", "XRP", "DOGE", "AVAX", "LINK"]]];
  let acctFilter = "all";
  function acctStatus() { const lc = state && state.lifecycle; if (!lc) return "active"; if (lc.phase === "breached") return "failed"; if (lc.phase === "funded" || lc.phase === "cashed") return "funded"; return "active"; }
  function openNewAccount() {
    openDrawer(`<div class="vh"><h3>New account</h3></div>
      <p class="dim" style="margin:0 0 10px">Pick a MyFundedPerps account type — it starts on your current instrument.</p>
      <label>Account type</label><select id="naPreset">${presetOptions("elite_10k")}</select>
      <div style="display:flex;gap:8px;margin-top:18px"><button class="btn ghost" id="naCancel">Cancel</button><div class="spacer" style="flex:1"></div><button class="btn gold" id="naStart">Start account</button></div>`);
    $("#naCancel").onclick = closeDrawer;
    $("#naStart").onclick = async () => {
      try { state = await api("/api/session", "POST", { market: state ? state.market : "NAS100", mode: "live", preset: $("#naPreset").value }); closeDrawer(); renderDesk(); }
      catch (e) { alert(e.message); }
    };
  }
  document.addEventListener("click", e => { if (!e.target.closest(".deskhead")) ["acctMenu", "assetMenu"].forEach(id => { const m = $("#" + id); if (m) m.classList.remove("on"); }); });
  if ($("#assetChip")) $("#assetChip").onclick = e => {
    e.stopPropagation();
    const m = $("#assetMenu"); $("#acctMenu") && $("#acctMenu").classList.remove("on");
    m.innerHTML = ASSET_GROUPS.map(([g, arr]) => `<div class="menu-sec">${g}</div>` +
      arr.map(a => `<div class="menu-row ${state && state.market === a ? "on" : ""}" data-asset="${a}">${a}</div>`).join("")).join("");
    $$("#assetMenu [data-asset]").forEach(r => r.onclick = async () => {
      m.classList.remove("on");
      if (state && state.market === r.dataset.asset) return;
      try { state = await api("/api/live/market", "POST", { market: r.dataset.asset }); renderDesk(); }
      catch (err) { alert(err.message); }
    });
    m.classList.toggle("on");
  };
  if ($("#acctChip")) $("#acctChip").onclick = async e => {
    e.stopPropagation();
    const m = $("#acctMenu"); $("#assetMenu") && $("#assetMenu").classList.remove("on");
    const wasOpen = m.classList.contains("on");
    let data = { accounts: [], current: null };
    try { data = await api("/api/accounts"); } catch (err) {}
    const filt = acctFilter === "all" ? data.accounts : data.accounts.filter(a => a.status === acctFilter);
    m.innerHTML =
      `<div class="menu-filter">${["all", "active", "funded", "failed"].map(f => `<button class="${acctFilter === f ? "on" : ""}" data-f="${f}">${f}</button>`).join("")}</div>` +
      (filt.length ? filt.map(a => `<div class="menu-row ${a.current ? "on" : ""}" data-sw="${a.id}"><span class="acct-dot ${a.status}"></span>${a.label}<span class="mr-sub ${a.pnl >= 0 ? "up" : "down"}">${a.pnl >= 0 ? "+" : ""}${money(a.pnl)}</span></div>`).join("")
        : `<div class="menu-sec">no ${acctFilter} accounts</div>`) +
      `<div class="menu-row newacct" data-new="1">+ New account</div>` +
      `<div class="menu-row wipe" data-wipe="1">Wipe device data</div>`;
    $$("#acctMenu [data-f]").forEach(b => b.onclick = async ev => { ev.stopPropagation(); acctFilter = b.dataset.f; m.classList.remove("on"); await $("#acctChip").onclick(ev); });
    const wr = $("#acctMenu [data-wipe]"); if (wr) wr.onclick = async () => {
      m.classList.remove("on");
      if (!confirm("Wipe device data? This clears your stored API key, every saved account, and the journal on this device. This can't be undone.")) return;
      try { await api("/api/reset", "POST"); } catch (e) {}
      try { localStorage.removeItem("dryrun_draw"); localStorage.removeItem("dryrun_chartstyle"); } catch (e) {}
      location.reload();
    };
    $$("#acctMenu [data-sw]").forEach(r => r.onclick = async () => {
      m.classList.remove("on");
      if (r.dataset.sw === data.current) return;
      try { state = await api("/api/account/switch", "POST", { id: r.dataset.sw }); renderDesk(); }
      catch (err) { alert(err.message); }
    });
    const nr = $("#acctMenu [data-new]"); if (nr) nr.onclick = () => { m.classList.remove("on"); openNewAccount(); };
    if (!wasOpen) m.classList.add("on");
  };

  // ---------- drawing toolbar toggle + candle-close countdown ----------
  let drawbarOn = false;
  function applyDrawbar() { const d = $("#drawbar"); if (d) d.style.display = drawbarOn ? "flex" : "none"; const b = $("#drawToggle"); if (b) b.classList.toggle("on", drawbarOn); }
  if ($("#drawToggle")) $("#drawToggle").onclick = () => {
    drawbarOn = !drawbarOn;
    // closing the toolbar drops back to the cursor so clicks stop drawing
    if (!drawbarOn) { drawTool = "cursor"; selDraw = -1; if (typeof renderDrawbar === "function") renderDrawbar(); }
    applyDrawbar(); redrawChart();
  };
  const TF_SEC = { "1m": 60, "2m": 120, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "D": 86400 };
  function countdownText() {
    if (!state || !state.live || !state.candles || !state.candles.length) return "";
    const sec = TF_SEC[state.timeframe]; if (!sec) return "";
    const last = state.candles[state.candles.length - 1].t;
    let rem = sec - ((Date.now() / 1000 - last) % sec);
    if (rem < 0 || rem > sec) rem = sec;
    const m = Math.floor(rem / 60), s = Math.floor(rem % 60);
    return (sec >= 3600 ? Math.floor(rem / 3600) + "h " + (m % 60) + "m" : (m ? m + ":" + String(s).padStart(2, "0") : s + "s"));
  }
  setInterval(() => {
    if (state && state.live) {
      state.countdown = countdownText();
      if (!draggingOrder && !panning && !movingDraw && !reshaping && !drawStart) redrawChart();
    }
  }, 1000);

  // ---------- desk indicators (Pine) ----------
  const IND_EXAMPLE = `//@version=5\nindicator("MAs + RSI")\nplot(ta.ema(close, 9), title="EMA 9", color=color.orange)\nplot(ta.ema(close, 21), title="EMA 21", color=color.blue)\nplot(ta.rsi(close, 14), title="RSI", color=color.purple)`;
  if ($("#chartCog")) $("#chartCog").onclick = openChartSettings;
  $("#indicatorsBtn").onclick = async () => {
    let cur = "";
    try { cur = (await api("/api/indicators")).src || ""; } catch (e) {}
    openDrawer(`<div class="vh"><h3>Indicators</h3></div>
      <p class="dim" style="margin:0 0 8px">Tap a preset to add it, or write your own Pine v5 below. MAs draw on price; oscillators (RSI) get their own pane.</p>
      <label>Presets</label>
      <div class="ind-presets" id="indPresets">
        <button data-snip='plot(ta.ema(close, 9), title="EMA 9", color=color.orange)'>EMA 9</button>
        <button data-snip='plot(ta.ema(close, 21), title="EMA 21", color=color.blue)'>EMA 21</button>
        <button data-snip='plot(ta.ema(close, 50), title="EMA 50", color=color.aqua)'>EMA 50</button>
        <button data-snip='plot(ta.ema(close, 200), title="EMA 200", color=color.red)'>EMA 200</button>
        <button data-snip='plot(ta.sma(close, 50), title="SMA 50", color=color.yellow)'>SMA 50</button>
        <button data-snip='plot(ta.sma(close, 200), title="SMA 200", color=color.white)'>SMA 200</button>
        <button data-snip='plot(ta.rsi(close, 14), title="RSI 14", color=color.purple)'>RSI 14</button>
        <button data-snip='plot(ta.ema(close, 12) - ta.ema(close, 26), title="MACD", color=color.aqua)'>MACD</button>
        <button data-snip='plot(ta.highest(high, 20), title="Donchian High", color=color.green)
plot(ta.lowest(low, 20), title="Donchian Low", color=color.red)'>Donchian 20</button>
      </div>
      <label>Pine script</label>
      <textarea id="indSrc" rows="9" spellcheck="false" style="font-family:var(--mono);font-size:12px">${cur || IND_EXAMPLE}</textarea>
      <p class="note-inline">Supports close/open/high/low/hl2, ta.sma · ema · rsi · highest · lowest · crossover, plot(), arithmetic &amp; logic.</p>
      <p class="status-line" id="indStatus"></p>
      <div style="display:flex;gap:8px;margin-top:14px">
        <button class="btn ghost down" id="indClear">Clear</button>
        <div class="spacer" style="flex:1"></div>
        <button class="btn ghost" id="indCancel">Close</button>
        <button class="btn brass" id="indApply">Apply</button></div>`);
    $$("#indPresets button").forEach(b => b.onclick = () => {
      const ta = $("#indSrc");
      let v = ta.value.trim();
      if (!/^\/\/@version|indicator\(/m.test(v)) v = `//@version=5\nindicator("Indicators")`;
      ta.value = v + "\n" + b.dataset.snip;
    });
    $("#indCancel").onclick = closeDrawer;
    $("#indClear").onclick = async () => { await api("/api/indicators", "POST", { src: "" }); await refreshState(); closeDrawer(); };
    $("#indApply").onclick = async () => {
      try {
        const r = await api("/api/indicators", "POST", { src: $("#indSrc").value });
        $("#indStatus").textContent = r.plots && r.plots.length ? `Drawing ${r.plots.length} plot(s): ${r.plots.map(p => p.title).join(", ")}` : "Applied — no plot() lines found.";
        await refreshState();
      } catch (e) { $("#indStatus").textContent = e.message; }
    };
  };
  async function refreshState() {
    if (draggingOrder || panning || movingDraw || reshaping || drawStart) return;  // don't fight the user mid-interaction
    try { applyLive(await api("/api/state")); } catch (e) {}
  }
  window.gpRefresh = refreshState;  // programmatic re-render hook
  $("#closeBtn").onclick = async () => { try { state = (await api("/api/close", "POST")).state; $("#stop").value = ""; $("#target").value = ""; renderDesk(); } catch (e) { alert(e.message); } };

  // ---------- bottom positions dock (Positions / Orders / History) ----------
  let dockTab = "open";
  $$(".pd-tab").forEach(t => t.onclick = () => { dockTab = t.dataset.pd; $$(".pd-tab").forEach(x => x.classList.toggle("on", x === t)); renderDock(!!(state && state.position)); });
  async function dockClose() { try { state = (await api("/api/close", "POST")).state; $("#stop").value = ""; $("#target").value = ""; renderDesk(); } catch (e) { alert(e.message); } }
  function renderDock(inPos) {
    const body = $("#posDockBody"); if (!body || !state) return;
    const pr = precision(), p = state.position, pend = state.pending || [], hist = state.trades || [];
    if ($("#pdOpenN")) $("#pdOpenN").textContent = inPos ? 1 : 0;
    if ($("#pdOrdersN")) $("#pdOrdersN").textContent = pend.length;
    if (dockTab === "open") {
      if (!inPos) { body.innerHTML = '<div class="pd-empty">No open position.</div>'; return; }
      const mark = curPrice();
      body.innerHTML = `<table class="pd-table"><thead><tr><th>Market</th><th>Side</th><th class="r">Size</th><th class="r">Entry</th><th class="r">Mark</th><th class="r">SL</th><th class="r">TP</th><th class="r">uPnL</th><th></th></tr></thead><tbody>
        <tr><td class="mk">${state.market}</td>
        <td><span class="pd-side ${p.side}">${p.side.toUpperCase()}</span></td>
        <td class="r num">${p.size}</td>
        <td class="r num">${(+p.entry).toFixed(pr)}</td>
        <td class="r num">${mark != null ? mark.toFixed(pr) : "—"}</td>
        <td class="r num ${p.stop != null ? "down" : "faint"}">${p.stop != null ? (+p.stop).toFixed(pr) : "—"}</td>
        <td class="r num ${p.target != null ? "up" : "faint"}">${p.target != null ? (+p.target).toFixed(pr) : "—"}</td>
        <td class="r num ${cls(p.open_pnl)}">${(p.open_pnl >= 0 ? "+" : "") + money(p.open_pnl)}</td>
        <td class="r"><button class="btn danger sm" id="dockClose">Close</button></td></tr></tbody></table>`;
      const cb = $("#dockClose"); if (cb) cb.onclick = dockClose;
    } else if (dockTab === "orders") {
      if (!pend.length) { body.innerHTML = '<div class="pd-empty">No working orders.</div>'; return; }
      body.innerHTML = `<table class="pd-table"><thead><tr><th>Type</th><th>Side</th><th class="r">Trigger</th><th class="r">Size</th><th class="r">SL</th><th class="r">TP</th><th></th></tr></thead><tbody>` +
        pend.map(o => `<tr><td>${o.type === "stop_limit" ? "Stop-limit" : o.type[0].toUpperCase() + o.type.slice(1)}</td>
        <td><span class="pd-side ${o.side}">${o.side === "long" ? "BUY" : "SELL"}</span></td>
        <td class="r num">${(+o.price).toFixed(pr)}${o.limit_price ? " → " + (+o.limit_price).toFixed(pr) : ""}</td>
        <td class="r num">${o.size}</td>
        <td class="r num faint">${o.stop != null ? (+o.stop).toFixed(pr) : "—"}</td>
        <td class="r num faint">${o.target != null ? (+o.target).toFixed(pr) : "—"}</td>
        <td class="r"><button class="pd-cancel" data-oid="${o.id}">✕</button></td></tr>`).join("") + `</tbody></table>`;
      $$("#posDockBody .pd-cancel").forEach(b => b.onclick = () => cancelPending(+b.dataset.oid));
    } else {
      if (!hist.length) { body.innerHTML = '<div class="pd-empty">No closed trades yet.</div>'; return; }
      body.innerHTML = `<table class="pd-table"><thead><tr><th>Side</th><th class="r">Size</th><th class="r">Entry</th><th class="r">Exit</th><th class="r">R</th><th>Reason</th><th class="r">P&L</th></tr></thead><tbody>` +
        hist.slice(-25).reverse().map(t => `<tr><td><span class="pd-side ${t.side}">${t.side.toUpperCase()}</span></td>
        <td class="r num">${t.size}</td><td class="r num">${(+t.entry).toFixed(pr)}</td><td class="r num">${(+t.exit).toFixed(pr)}</td>
        <td class="r num">${t.r_multiple != null ? (+t.r_multiple).toFixed(2) + "R" : "—"}</td>
        <td class="faint">${t.reason || ""}</td>
        <td class="r num ${cls(t.pnl)}">${(t.pnl >= 0 ? "+" : "") + money(t.pnl)}</td></tr>`).join("") + `</tbody></table>`;
    }
  }

  // ---------- chart navigation (pan / zoom) ----------
  let chartView = { count: 160, offset: 0 }, hoverPx = null;
  function clampView() {
    chartView.count = Math.max(24, Math.min(800, Math.round(chartView.count)));
    const total = state && state.candles ? state.candles.length : chartView.count;
    // negative offset = scroll past the latest candle into empty space (abyss),
    // like TradingView; allowed until only ~6 candles remain on screen
    const maxFuture = Math.max(10, Math.min(chartView.count - 6, total - 5));
    chartView.offset = Math.max(-maxFuture, Math.min(Math.round(chartView.offset), Math.max(0, total - 20)));
  }
  function resetView() { chartView = { count: 160, offset: 0 }; }

  // ---------- drawings (TradingView-style) ----------
  let drawTool = "cursor", drawColor = "#7c8cff", drawStart = null, pendingDraw = null, magnet = false;
  // trimmed to the tools people actually use (dropped extended/hray/arrow/ellipse)
  const DRAW_TOOLS = [["cursor", "⌖", "Cursor"], ["trend", "╱", "Trend line"], ["ray", "⟶", "Ray"],
                      ["hline", "─", "Horizontal line"], ["vline", "│", "Vertical line"], ["rect", "▭", "Rectangle"],
                      ["fib", "ƒ", "Fib retracement"], ["measure", "↕", "Measure"],
                      ["long", "⬆", "Long position"], ["short", "⬇", "Short position"],
                      ["brush", "✎", "Brush"], ["text", "T", "Text"]];
  const DRAW_COLORS = ["#7c8cff", "#e3b341", "#2fd98f", "#f26d78", "#4aa8ff", "#f3f5f7"];
  function drawKey() { return state ? state.market : "NAS100"; }
  function allDraw() { try { return JSON.parse(localStorage.getItem("dryrun_draw") || "{}"); } catch (e) { return {}; } }
  function curDraw() { return allDraw()[drawKey()] || []; }
  function setCurDraw(arr) { const o = allDraw(); o[drawKey()] = arr; try { localStorage.setItem("dryrun_draw", JSON.stringify(o)); } catch (e) {} }
  function renderDrawbar() {
    const el = $("#drawbar"); if (!el) return;
    // tools only — colour is changed per-object via the edit popup, not here
    el.innerHTML = DRAW_TOOLS.map(([k, g, t]) => `<button class="dt ${k === drawTool ? "on" : ""}" data-tool="${k}" title="${t}">${g}</button>`).join("")
      + `<span class="dt-sep"></span><button class="dt ${magnet ? "on" : ""}" id="dtMagnet" title="Magnet — snap to price">🧲</button>`
      + `<button class="dt" id="dtUndo" title="Undo">↶</button>`
      + `<button class="dt" id="dtClear" title="Delete all drawings">🗑</button>`;
    $$("#drawbar .dt[data-tool]").forEach(b => b.onclick = () => { drawTool = b.dataset.tool; selDraw = -1; hideDrawPopup(); renderDrawbar(); redrawChart(); });
    $("#dtMagnet").onclick = () => { magnet = !magnet; renderDrawbar(); };
    $("#dtUndo").onclick = () => { const a = curDraw(); a.pop(); setCurDraw(a); selDraw = -1; hideDrawPopup(); redrawChart(); };
    $("#dtClear").onclick = () => { if (confirm("Delete all drawings on this chart?")) { setCurDraw([]); selDraw = -1; hideDrawPopup(); redrawChart(); } };
  }
  // ---------- floating edit popup for a selected drawing (color + delete) ----------
  function hideDrawPopup() { const p = $("#drawPopup"); if (p) p.style.display = "none"; }
  function showDrawPopup() {
    const pop = $("#drawPopup"), cv = $("#chart"); if (!pop || !cv) return;
    const arr = curDraw(); if (selDraw < 0 || !arr[selDraw]) { hideDrawPopup(); return; }
    const anc = cv._drawAnchor;
    pop.innerHTML = DRAW_COLORS.map(c => `<button class="dp-c" data-color="${c}" style="color:${c}" title="color">●</button>`).join("")
      + `<span class="dp-sep"></span><button class="dp-del" title="Delete">🗑</button>`;
    pop.querySelectorAll(".dp-c").forEach(b => b.onclick = () => {
      const a = curDraw(); if (a[selDraw]) { a[selDraw].color = b.dataset.color; drawColor = b.dataset.color; setCurDraw(a); redrawChart(); showDrawPopup(); }
    });
    pop.querySelector(".dp-del").onclick = () => { const a = curDraw(); a.splice(selDraw, 1); setCurDraw(a); selDraw = -1; hideDrawPopup(); redrawChart(); };
    pop.style.display = "flex";
    // position above the anchor handle, clamped into the chart
    const wrap = cv.parentElement.getBoundingClientRect(), pw = pop.offsetWidth || 180, ph = pop.offsetHeight || 32;
    let left = (anc ? anc.x : 40) - pw / 2, top = (anc ? anc.y : 40) - ph - 10;
    left = Math.max(4, Math.min(left, wrap.width - pw - 4));
    if (top < 4) top = (anc ? anc.y : 40) + 16;
    pop.style.left = left + "px"; pop.style.top = top + "px";
  }
  // ---------- chart style (TradingView-like settings) ----------
  function hexToRgba(hex, a) {
    const m = /^#?([a-f\d]{2})([a-f\d]{2})([a-f\d]{2})$/i.exec(hex || "");
    if (!m) return hex;
    return `rgba(${parseInt(m[1], 16)},${parseInt(m[2], 16)},${parseInt(m[3], 16)},${a})`;
  }
  let chartStyle = Object.assign({}, DryRunChart.DEFAULT_STYLE);
  try { Object.assign(chartStyle, JSON.parse(localStorage.getItem("dryrun_chartstyle") || "{}")); } catch (e) {}
  function saveChartStyle() { try { localStorage.setItem("dryrun_chartstyle", JSON.stringify(chartStyle)); } catch (e) {} }
  function normStyle() {
    // derive area/baseline fill colors from the chosen solid colors
    chartStyle.areaTop = hexToRgba(chartStyle.areaLine, 0.26);
    chartStyle.areaBot = hexToRgba(chartStyle.areaLine, 0.0);
    chartStyle.baseUpFill = hexToRgba(chartStyle.baseUp, 0.16);
    chartStyle.baseDnFill = hexToRgba(chartStyle.baseDn, 0.16);
    return chartStyle;
  }
  function redrawChart() { if (!state) return; clampView(); state.chartView = chartView; state.hover = hoverPx; state.selDraw = selDraw; state.countdown = countdownText(); state.chartStyle = normStyle(); state.drawings = curDraw().concat(pendingDraw ? [pendingDraw] : []); DryRunChart.draw($("#chart"), state); }

  const CHART_TYPES = [["candles", "Candles"], ["hollow", "Hollow"], ["heikin", "Heikin Ashi"],
                       ["bars", "Bars"], ["line", "Line"], ["area", "Area"], ["baseline", "Baseline"]];
  function sw(key) { return `<input type="color" class="cs-swatch" data-k="${key}" value="${chartStyle[key]}">`; }
  function openChartSettings() {
    const t = chartStyle.type;
    const candleish = t === "candles" || t === "hollow" || t === "heikin" || t === "bars";
    const lineish = t === "line" || t === "area";
    const bodyGroup = candleish ? `
      <div class="cs-group"><h4>Body</h4>
        <div class="cs-two">
          <div><div class="sub">Up</div><div class="cs-pair">${sw("upBody")}<span>rising</span></div></div>
          <div><div class="sub">Down</div><div class="cs-pair">${sw("dnBody")}<span>falling</span></div></div>
        </div>
        ${t !== "bars" ? `<div class="cs-row"><label>Borders</label><input type="checkbox" data-k="borders" ${chartStyle.borders ? "checked" : ""}></div>
        <div class="cs-two"><div class="cs-pair">${sw("upBorder")}<span>up</span></div><div class="cs-pair">${sw("dnBorder")}<span>down</span></div></div>
        <div class="cs-row"><label>Wicks</label><input type="checkbox" data-k="wicks" ${chartStyle.wicks ? "checked" : ""}></div>
        <div class="cs-two"><div class="cs-pair">${sw("upWick")}<span>up</span></div><div class="cs-pair">${sw("dnWick")}<span>down</span></div></div>` : ""}
      </div>` : "";
    const lineGroup = lineish ? `
      <div class="cs-group"><h4>${t === "area" ? "Area" : "Line"}</h4>
        <div class="cs-pair">${sw(t === "area" ? "areaLine" : "lineColor")}<span>color</span></div>
        <div class="cs-row"><label>Width</label><input class="cs-num" type="number" min="1" max="6" step="1" data-k="lineWidth" value="${chartStyle.lineWidth}"></div>
      </div>` : "";
    const baseGroup = t === "baseline" ? `
      <div class="cs-group"><h4>Baseline</h4>
        <div class="cs-two"><div class="cs-pair">${sw("baseUp")}<span>above</span></div><div class="cs-pair">${sw("baseDn")}<span>below</span></div></div>
        <div class="cs-row"><label>Level <span class="sub">blank = first bar</span></label><input class="cs-num" type="number" step="any" data-k="baseValue" value="${chartStyle.baseValue == null ? "" : chartStyle.baseValue}"></div>
        <div class="cs-row"><label>Width</label><input class="cs-num" type="number" min="1" max="6" step="1" data-k="lineWidth" value="${chartStyle.lineWidth}"></div>
      </div>` : "";

    openDrawer(`<div class="vh"><h3>Chart settings</h3></div>
      <div class="cs-types">${CHART_TYPES.map(([k, l]) => `<button class="cs-type ${k === t ? "on" : ""}" data-type="${k}">${l}</button>`).join("")}</div>
      ${bodyGroup}${lineGroup}${baseGroup}
      <div class="cs-group"><h4>Canvas</h4>
        <div class="cs-row"><label>Background</label>${sw("bg")}</div>
        <div class="cs-row"><label>Horizontal grid</label><input type="checkbox" data-k="gridH" ${chartStyle.gridH ? "checked" : ""}></div>
        <div class="cs-row"><label>Vertical grid</label><input type="checkbox" data-k="gridV" ${chartStyle.gridV ? "checked" : ""}></div>
        <div class="cs-row"><label>Grid color</label>${sw("grid")}</div>
        <div class="cs-row"><label>Axis text</label>${sw("axisText")}</div>
      </div>
      <div class="cs-group"><h4>Price scale</h4>
        <div class="cs-row"><label>Position</label>
          <div class="segmented" style="width:150px;margin:0">
            <button data-scale="right" class="${chartStyle.scale !== "left" ? "on" : ""}">Right</button>
            <button data-scale="left" class="${chartStyle.scale === "left" ? "on" : ""}">Left</button></div></div>
        <div class="cs-row"><label>Decimals</label><input class="cs-num" type="number" min="0" max="5" step="1" data-k="precision" value="${chartStyle.precision}"></div>
      </div>
      <div style="display:flex;gap:8px;margin-top:18px">
        <button class="btn ghost down" id="csReset">Reset</button>
        <div class="spacer" style="flex:1"></div>
        <button class="btn brass" id="csDone">Done</button></div>`);

    const commit = () => { saveChartStyle(); redrawChart(); };
    $$("#drawer .cs-type").forEach(b => b.onclick = () => { chartStyle.type = b.dataset.type; commit(); openChartSettings(); });
    $$("#drawer [data-scale]").forEach(b => b.onclick = () => { chartStyle.scale = b.dataset.scale; commit(); openChartSettings(); });
    $$("#drawer input[type=color][data-k]").forEach(inp => inp.oninput = () => { chartStyle[inp.dataset.k] = inp.value; commit(); });
    $$("#drawer input[type=checkbox][data-k]").forEach(inp => inp.onchange = () => { chartStyle[inp.dataset.k] = inp.checked; commit(); });
    $$("#drawer input[type=number][data-k]").forEach(inp => inp.oninput = () => {
      const k = inp.dataset.k;
      if (k === "baseValue") chartStyle.baseValue = inp.value === "" ? null : +inp.value;
      else chartStyle[k] = +inp.value;
      commit();
    });
    $("#csReset").onclick = () => { chartStyle = Object.assign({}, DryRunChart.DEFAULT_STYLE); commit(); openChartSettings(); };
    $("#csDone").onclick = closeDrawer;
  }
  function fromPx(px, py) {
    const m = $("#chart")._map; if (!m) return { t: 0, price: 0 };
    const ds = m.drawnStart || 0;
    return { t: Math.round(m.t0 + ((px - m.padL) / m.wN - 0.5 - ds) * m.barMs), price: m.hi - (py - m.padT) / m.hP * (m.hi - m.lo) };
  }
  // magnet: snap a point to the nearest candle's O/H/L/C (TradingView-style)
  function snap(p) {
    if (!magnet || !state || !state.candles || !state.candles.length) return p;
    let best = null, bt = Infinity;
    for (const c of state.candles) { const d = Math.abs(c.t - p.t); if (d < bt) { bt = d; best = c; } }
    if (!best) return p;
    let price = best.c, pd = Infinity;
    for (const v of [best.o, best.h, best.l, best.c]) { const d = Math.abs(v - p.price); if (d < pd) { pd = d; price = v; } }
    return { t: best.t, price };
  }
  function dpt(px, py) { return snap(fromPx(px, py)); }
  let panning = false, panStartX = 0, panStartOff = 0;
  let selDraw = -1, movingDraw = false, moveStart = null, moveOrig = null, reshaping = null;
  function toPx(m, t, price) { return { x: m.padL + ((m.drawnStart || 0) + (t - m.t0) / m.barMs + 0.5) * m.wN, y: m.padT + (m.hi - price) / (m.hi - m.lo) * m.hP }; }
  function distToSeg(px, py, x1, y1, x2, y2) {
    const dx = x2 - x1, dy = y2 - y1, L2 = dx * dx + dy * dy || 1;
    let t = ((px - x1) * dx + (py - y1) * dy) / L2; t = Math.max(0, Math.min(1, t));
    return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
  }
  function hitDraw(px, py) {
    const m = $("#chart")._map; if (!m) return -1;
    const arr = curDraw(), TOL = 7;
    for (let i = arr.length - 1; i >= 0; i--) {
      const d = arr[i];
      if (d.type === "hline" || d.type === "hray") { if (Math.abs(py - toPx(m, m.t0, d.a.price).y) <= TOL && (d.type === "hline" || px >= toPx(m, d.a.t, d.a.price).x - TOL)) return i; }
      else if (d.type === "vline") { if (Math.abs(px - toPx(m, d.a.t, d.a.price).x) <= TOL) return i; }
      else if (d.type === "text") { const p = toPx(m, d.a.t, d.a.price); if (px >= p.x - 6 && px <= p.x + 80 && Math.abs(py - p.y) < 16) return i; }
      else if (d.type === "rect" || d.type === "ellipse" || d.type === "measure" || d.type === "long" || d.type === "short") {
        const a = toPx(m, d.a.t, d.a.price), b = toPx(m, d.b.t, d.b.price);
        const x1 = Math.min(a.x, b.x), x2 = Math.max(a.x, b.x), y1 = Math.min(a.y, b.y), y2 = Math.max(a.y, b.y);
        if (px >= x1 - TOL && px <= x2 + TOL && py >= y1 - TOL && py <= y2 + TOL &&
          (Math.abs(px - x1) < TOL || Math.abs(px - x2) < TOL || Math.abs(py - y1) < TOL || Math.abs(py - y2) < TOL)) return i;
      } else if (d.type === "fib") {
        const x1 = toPx(m, d.a.t, d.a.price).x, x2 = toPx(m, d.b.t, d.b.price).x, lo = Math.min(x1, x2), hi = Math.max(x1, x2);
        if (px >= lo - TOL && px <= hi + TOL) for (const lv of [0, 0.236, 0.382, 0.5, 0.618, 0.786, 1]) { const yy = toPx(m, m.t0, d.a.price + (d.b.price - d.a.price) * lv).y; if (Math.abs(py - yy) <= TOL) return i; }
      } else if (d.type === "brush") {
        const q = d.pts || []; for (let k = 1; k < q.length; k++) { const a = toPx(m, q[k - 1].t, q[k - 1].price), b = toPx(m, q[k].t, q[k].price); if (distToSeg(px, py, a.x, a.y, b.x, b.y) <= TOL) return i; }
      } else { const a = toPx(m, d.a.t, d.a.price), b = toPx(m, d.b.t, d.b.price); if (distToSeg(px, py, a.x, a.y, b.x, b.y) <= TOL) return i; }
    }
    return -1;
  }
  // ---------- on-chart order lines (entry / stop / target) ----------
  let draggingOrder = null, orderDragOff = 0;
  function hitOrderLine(px, py) {
    const cv = $("#chart"); const lines = cv && cv._orderLines; if (!lines || !lines.length) return null;
    for (const L of lines)
      if (px >= L.close.x && px <= L.close.x + L.close.w && py >= L.close.y && py <= L.close.y + L.close.h)
        return { kind: L.kind, action: "close" };
    for (const L of lines) {
      const onPill = px >= L.pill.x && px <= L.pill.x + L.pill.w && py >= L.pill.y && py <= L.pill.y + L.pill.h;
      if (L.kind === "addstop" || L.kind === "addtarget") { if (onPill) return { kind: L.kind, action: "add" }; continue; }
      if (onPill || Math.abs(py - L.y) <= 11) return { kind: L.kind, action: L.kind === "entry" ? "none" : "drag" };
    }
    return null;
  }
  async function closeOrderLine(kind) {
    try {
      if (kind === "entry") state = (await api("/api/close", "POST")).state;
      else if (kind === "target") state = (await api("/api/set_target", "POST", { target: null })).state;
      else if (kind === "stop") state = (await api("/api/move_stop", "POST", { stop: null })).state;
      renderDesk();
    } catch (e) { alert(e.message); }
  }
  async function addLevel(kind) {
    if (!state || !state.position) return;
    const p = state.position, entry = +p.entry, pr = precision();
    try {
      if (kind === "addstop") { const s = p.side === "long" ? entry * 0.997 : entry * 1.003; state = (await api("/api/move_stop", "POST", { stop: +s.toFixed(pr) })).state; }
      else { const t = p.side === "long" ? entry * 1.006 : entry * 0.994; state = (await api("/api/set_target", "POST", { target: +t.toFixed(pr) })).state; }
      renderDesk();
    } catch (e) { alert(e.message); }
  }
  (function wireDraw() {
    const cv = $("#chart"); if (!cv) return;
    cv.addEventListener("wheel", e => {
      if (!state || !cv._map) return;
      e.preventDefault();
      chartView.count *= (e.deltaY > 0 ? 1.12 : 0.89);
      clampView(); redrawChart();
    }, { passive: false });
    cv.addEventListener("dblclick", () => { if (!state) return; resetView(); redrawChart(); });
    cv.addEventListener("mousedown", e => {
      if (!state || !cv._map) return;
      if (drawTool === "cursor") {
        const ol = hitOrderLine(e.offsetX, e.offsetY);
        if (ol) {
          if (ol.action === "close") { closeOrderLine(ol.kind); return; }
          if (ol.action === "add") { addLevel(ol.kind); return; }
          if (ol.action === "drag") {
            draggingOrder = ol.kind;
            // grab-offset so the line stays where you grabbed it (no initial jump)
            const cur = state.position ? state.position[ol.kind] : null;
            orderDragOff = cur != null ? fromPx(e.offsetX, e.offsetY).price - cur : 0;
            cv.style.cursor = "ns-resize"; return;
          }
        }
        // endpoint reshape — drag a handle of the selected drawing (TradingView-style)
        const hh = cv._drawHandles;
        if (hh && selDraw >= 0) {
          for (const h of hh) if (Math.abs(e.offsetX - h.x) <= 7 && Math.abs(e.offsetY - h.y) <= 7) {
            reshaping = h.which; moveOrig = JSON.parse(JSON.stringify(curDraw()[selDraw])); cv.style.cursor = "crosshair"; hideDrawPopup(); return;
          }
        }
        const hit = hitDraw(e.offsetX, e.offsetY);
        if (hit >= 0) {   // select (shows edit popup) + start moving
          selDraw = hit; movingDraw = true; moveStart = fromPx(e.offsetX, e.offsetY);
          moveOrig = JSON.parse(JSON.stringify(curDraw()[hit])); cv.style.cursor = "move"; hideDrawPopup(); redrawChart(); return;
        }
        selDraw = -1; hideDrawPopup();     // empty space → pan
        panning = true; panStartX = e.offsetX; panStartOff = chartView.offset; cv.style.cursor = "grabbing"; redrawChart(); return;
      }
      const p = dpt(e.offsetX, e.offsetY);
      if (drawTool === "hline") { const a = curDraw(); a.push({ type: "hline", a: { price: p.price }, color: drawColor }); setCurDraw(a); redrawChart(); return; }
      if (drawTool === "vline") { const a = curDraw(); a.push({ type: "vline", a: { t: p.t }, color: drawColor }); setCurDraw(a); redrawChart(); return; }
      if (drawTool === "hray") { const a = curDraw(); a.push({ type: "hray", a: p, color: drawColor }); setCurDraw(a); redrawChart(); return; }
      if (drawTool === "text") { const t = prompt("Label text:"); if (t) { const a = curDraw(); a.push({ type: "text", a: p, text: t, color: drawColor }); setCurDraw(a); redrawChart(); } return; }
      if (drawTool === "brush") { drawStart = p; pendingDraw = { type: "brush", pts: [fromPx(e.offsetX, e.offsetY)], color: drawColor }; return; }
      drawStart = p; pendingDraw = { type: drawTool, a: p, b: p, color: drawColor };
    });
    cv.addEventListener("mousemove", e => {
      if (draggingOrder && state.position) {
        const p = fromPx(e.offsetX, e.offsetY);
        state.position[draggingOrder] = +(p.price - orderDragOff).toFixed(precision());
        state.chartView = chartView; state.chartStyle = normStyle(); state.drawings = curDraw();
        DryRunChart.draw(cv, state); return;
      }
      if (reshaping && moveOrig && selDraw >= 0) {   // drag one endpoint to reshape
        const p = dpt(e.offsetX, e.offsetY);
        const arr = curDraw(), d = JSON.parse(JSON.stringify(moveOrig)), anc = d[reshaping];
        if (anc) { if (anc.price != null) anc.price = p.price; if (anc.t != null) anc.t = p.t; }
        arr[selDraw] = d; state.drawings = arr.concat(pendingDraw ? [pendingDraw] : []); state.selDraw = selDraw; state.chartView = chartView; state.chartStyle = normStyle(); DryRunChart.draw(cv, state); return;
      }
      if (movingDraw && moveOrig) {
        const p = fromPx(e.offsetX, e.offsetY), dP = p.price - moveStart.price, dT = p.t - moveStart.t;
        const arr = curDraw(), d = JSON.parse(JSON.stringify(moveOrig));
        if (d.a) { if (d.a.price != null) d.a.price += dP; if (d.a.t != null) d.a.t += dT; }
        if (d.b) { if (d.b.price != null) d.b.price += dP; if (d.b.t != null) d.b.t += dT; }
        if (d.pts) d.pts = d.pts.map(pt => ({ t: pt.t + dT, price: pt.price + dP }));
        arr[selDraw] = d; state.drawings = arr.concat(pendingDraw ? [pendingDraw] : []); state.selDraw = selDraw; state.chartView = chartView; state.chartStyle = normStyle(); DryRunChart.draw(cv, state); return;
      }
      if (panning && cv._map) { const dx = e.offsetX - panStartX; chartView.offset = panStartOff + dx / (cv._map.wN || 6); clampView(); redrawChart(); return; }
      if (drawStart && pendingDraw) {
        if (pendingDraw.type === "brush") pendingDraw.pts.push(fromPx(e.offsetX, e.offsetY));  // freehand: no snap
        else pendingDraw.b = dpt(e.offsetX, e.offsetY);
        redrawChart(); return;
      }
      // hover: crosshair + cursor hints for order lines / drawings
      const ol = hitOrderLine(e.offsetX, e.offsetY);
      cv.style.cursor = ol ? ((ol.action === "close" || ol.action === "add") ? "pointer" : ol.action === "drag" ? "ns-resize" : "")
        : (drawTool === "cursor" && hitDraw(e.offsetX, e.offsetY) >= 0) ? "move" : "";
      hoverPx = { x: e.offsetX, y: e.offsetY }; redrawChart();
    });
    cv.addEventListener("mouseleave", () => { if (!panning && !drawStart && !movingDraw) { hoverPx = null; redrawChart(); } });
    window.addEventListener("mouseup", () => {
      if (draggingOrder) {
        const kind = draggingOrder; draggingOrder = null;
        const c = $("#chart"); if (c) c.style.cursor = "";
        const price = state && state.position ? state.position[kind] : null;
        (async () => {
          try {
            if (kind === "stop") state = (await api("/api/move_stop", "POST", { stop: price })).state;
            else if (kind === "target") state = (await api("/api/set_target", "POST", { target: price })).state;
            renderDesk();
          } catch (e) { refreshState(); }   // invalid side → silently snap the line back
        })();
        return;
      }
      if (reshaping) { setCurDraw(curDraw()); reshaping = null; moveOrig = null; const c = $("#chart"); if (c) c.style.cursor = ""; redrawChart(); showDrawPopup(); }
      if (movingDraw) { setCurDraw(curDraw()); movingDraw = false; moveOrig = null; const c = $("#chart"); if (c) c.style.cursor = ""; redrawChart(); showDrawPopup(); }
      if (panning) { panning = false; const cv2 = $("#chart"); if (cv2) cv2.style.cursor = ""; }
      if (drawStart && pendingDraw) { const a = curDraw(); a.push(pendingDraw); setCurDraw(a); drawStart = null; pendingDraw = null; redrawChart(); }
    });
    window.addEventListener("keydown", e => {
      if ((e.key === "Delete" || e.key === "Backspace") && selDraw >= 0 && document.activeElement === document.body) {
        const a = curDraw(); a.splice(selDraw, 1); setCurDraw(a); selDraw = -1; hideDrawPopup(); redrawChart(); e.preventDefault();
      }
      if (e.key === "Escape") { selDraw = -1; hideDrawPopup(); redrawChart(); }
    });
  })();

  // Lightweight live update: on every tick we only redraw the canvas + refresh the
  // live numbers. Full renderDesk (which rebuilds the tf bar, draw toolbar, ticket
  // and position grid) runs ONLY when the structure changes — otherwise the DOM
  // rebuild on every tick makes the whole desk flash and fights drag interactions.
  function sameStructure(a, b) {
    if (!a || !b) return false;
    const acc = x => x.account || {}, lc = x => x.lifecycle || {};
    return (!!a.position === !!b.position) && a.timeframe === b.timeframe && a.market === b.market
      && a.account_id === b.account_id && lc(a).phase === lc(b).phase
      && !!acc(a).breached === !!acc(b).breached && !!acc(a).eligible === !!acc(b).eligible
      && a.live === b.live && a.feed_ok === b.feed_ok;
  }
  let _lastFeedOk = null;
  function applyLive(ns) {
    if (!sameStructure(state, ns)) { state = ns; renderDesk(); return; }
    state = ns;
    redrawChart();                 // canvas only — no HTML rebuild, no flash
    const p = precision(), lp = curPrice();
    if ($("#lastPx")) {
      let dir = "up", chg = "";
      if (state.candles && state.candles.length && lp != null) {
        const b0 = state.candles[0].o || state.candles[0].c;
        if (b0) { const d = (lp - b0) / b0 * 100; dir = d < 0 ? "down" : "up"; chg = (d >= 0 ? "+" : "") + d.toFixed(2) + "%"; }
      }
      $("#lastPx").textContent = lp != null ? lp.toFixed(p) : "—"; $("#lastPx").className = "hpx-v num " + dir;
      $("#pxChg").textContent = chg; $("#pxChg").className = "hpx-c num " + dir;
    }
    renderGauge(state.account);
    if ($("#stMarket")) $("#stMarket").textContent = state.market;
    if (state.position && $("#posPnl")) {
      $("#posPnl").textContent = (state.position.open_pnl >= 0 ? "+" : "") + money(state.position.open_pnl);
      $("#posPnl").className = "pos-pnl num " + cls(state.position.open_pnl);
    }
  }

  function renderDesk() {
    if (!state) return;
    clampView();
    state.chartView = chartView;
    state.chartStyle = normStyle();
    state.drawings = curDraw();
    state.countdown = countdownText();
    DryRunChart.draw($("#chart"), state);
    renderDrawbar();
    const a = state.account;
    renderTfbar();
    // tape (persistent account strip)
    if ($("#stMarket")) $("#stMarket").textContent = state.market;
    if ($("#stTf")) $("#stTf").textContent = state.timeframe || "";
    // deskhead
    const p = precision(), lp = curPrice();
    $("#assetName").textContent = state.market;
    $("#levChip").textContent = state.leverage ? (state.leverage >= 1000 ? "cross" : state.leverage + "×") : "—";
    $("#lastPx").textContent = lp != null ? lp.toFixed(p) : "—";
    let chg = "", dir = "up";
    if (state.candles && state.candles.length && lp != null) {
      const base0 = state.candles[0].o || state.candles[0].c;
      if (base0) { const d = (lp - base0) / base0 * 100; dir = d < 0 ? "down" : "up"; chg = (d >= 0 ? "+" : "") + d.toFixed(2) + "%"; }
    }
    $("#pxChg").textContent = chg; $("#pxChg").className = "hpx-c num " + dir;
    $("#lastPx").className = "hpx-v num " + dir;
    $("#headLive").innerHTML = !state.live ? "" :
      (state.feed_ok ? '<span class="live-dot"></span>LIVE' : '<span class="live-dot off"></span>RECONNECTING');
    $("#barInfo").textContent = state.bar_count ? `${state.bar_count} bars · ${state.timeframe}` : "waiting for first price";
    manageLive();
    renderGauge(a);
    if ($("#view-account") && $("#view-account").classList.contains("on")) renderAccount();
    renderAcctChip();
    const _lc = state.lifecycle || {};
    $("#deskBanner").innerHTML = a.breached
      ? `<div class="banner bad">Floor breached (${a.breached}). This account is done.</div>`
      : (_lc.phase === "funded" && _lc.passed_day) ? `<div class="banner good big">✓ Evaluation passed — account funded</div>`
      : (a.eligible && a.profit_target) ? `<div class="banner good">Target hit inside the rules — this account would pass.</div>` : "";
    const inPos = !!state.position;
    // revamp: ticket stays visible; positions live in the bottom dock
    $("#ticket").style.display = "block";
    $("#manage").style.display = "none";
    renderDock(inPos);
    $("#maxSize").textContent = state.max_size ? `max ${state.max_size}` : "";
    // leverage slider: cap to the account max, reflect the chosen value
    const sl = $("#levSlider");
    if (sl) {
      const cap = state.max_leverage || 40;
      sl.max = cap;
      if (document.activeElement !== sl) sl.value = state.leverage || cap;
      $("#levVal").textContent = (state.leverage || cap) + "×";
      $("#levEnd").textContent = cap + "× max";
    }
    // pending (working) orders
    const pend = state.pending || [];
    const pr2 = precision();
    $("#pendingList").innerHTML = pend.length ? (
      `<div class="pend-head">Working orders</div>` + pend.map(o => {
        const nm = (o.type === "stop_limit" ? "Stop-limit" : o.type[0].toUpperCase() + o.type.slice(1));
        const sd = o.side === "long" ? "Buy" : "Sell";
        return `<div class="pend-row">
          <span class="pend-side ${o.side}">${sd}</span>
          <span class="pend-type">${nm}</span>
          <span class="num pend-px">@ ${(+o.price).toFixed(pr2)}${o.limit_price ? " → " + (+o.limit_price).toFixed(pr2) : ""}</span>
          <span class="num pend-sz">${o.size}</span>
          <button class="pend-x" data-oid="${o.id}" title="Cancel">✕</button>
        </div>`;
      }).join("")
    ) : "";
    $$("#pendingList .pend-x").forEach(b => b.onclick = () => cancelPending(+b.dataset.oid));
    $("#submitOrder").disabled = !!a.breached;
    if (inPos) renderPosition(state.position);
    setSide(side);
  }
  function renderPosition(p) {
    const pr = precision();
    $("#posSide").textContent = p.side.toUpperCase() + " · " + p.size;
    $("#posSide").className = "pos-side num " + p.side;
    $("#posPnl").textContent = (p.open_pnl >= 0 ? "+" : "") + money(p.open_pnl);
    $("#posPnl").className = "pos-pnl num " + cls(p.open_pnl);
    $("#posGrid").innerHTML =
      `<div class="r"><span class="k">Entry</span><span class="num">${(+p.entry).toFixed(pr)}</span></div>
       <div class="r"><span class="k">R</span><span class="num">${p.stop != null ? p.open_r + "R" : "—"}</span></div>
       <div class="r"><span class="k">Stop</span><span class="num ${p.stop != null ? "down" : ""}">${p.stop != null ? (+p.stop).toFixed(pr) : "none"}</span></div>
       <div class="r"><span class="k">Target</span><span class="num ${p.target != null ? "up" : ""}">${p.target != null ? (+p.target).toFixed(pr) : "none"}</span></div>`;
    if (document.activeElement !== $("#newStop")) $("#newStop").value = p.stop != null ? (+p.stop).toFixed(pr) : "";
    if (document.activeElement !== $("#newTarget")) $("#newTarget").value = p.target != null ? (+p.target).toFixed(pr) : "";
  }
  function renderAcctChip() {
    const lc = state.lifecycle, a = state.account;
    let st = "active";
    if (lc) { if (lc.phase === "breached") st = "failed"; else if (lc.phase === "funded" || lc.phase === "cashed") st = "funded"; }
    $("#acctDot").className = "acct-dot " + st;
    const sz = a.start_equity >= 1000 ? "$" + Math.round(a.start_equity / 1000) + "K" : "$" + a.start_equity;
    // name reflects the live PHASE (Eval → Funded → …), not the account kind
    const phaseWord = { eval: "Eval", funded: "Funded", breached: "Failed", climb: "Ascent", cashed: "Cashed" };
    const w = lc ? (phaseWord[lc.phase] || "") : "";
    $("#acctName").textContent = sz + (w ? " " + w : "");
  }
  function renderGauge(a) {
    const targetEq = a.profit_target ? a.start_equity + a.profit_target : a.high_water + (a.start_equity - a.floor);
    const span = targetEq - a.floor;
    const pct = Math.max(0, Math.min(1, span > 0 ? (a.equity - a.floor) / span : 0));
    const balance = a.equity;
    const openPnl = (state && state.position && state.position.open_pnl) || 0;
    const equity = balance + openPnl;
    if ($("#hdrBalance")) $("#hdrBalance").textContent = money(balance);
    const eq = $("#gaugeEq");
    if (eq) { eq.textContent = money(equity); eq.className = "num " + cls(equity - a.start_equity); }
    // Max Drawdown — room remaining toward the floor
    const maxLoss = Math.max(0, a.start_equity - a.floor);
    const roomPct = maxLoss > 0 ? Math.max(0, Math.min(1, a.room_to_floor / maxLoss)) : 0;
    if ($("#barDD")) { $("#barDD").style.width = (roomPct * 100) + "%"; $("#barDD").classList.toggle("warn", roomPct < 0.25); }
    if ($("#barDDTxt")) $("#barDDTxt").textContent = money(a.room_to_floor) + " left";
    // Profit Target — progress toward the target
    if (a.profit_target) {
      const tp = Math.max(0, Math.min(1, (a.total_profit || 0) / a.profit_target));
      if ($("#barTgt")) $("#barTgt").style.width = (tp * 100) + "%";
      if ($("#barTgtTxt")) $("#barTgtTxt").textContent = money(a.total_profit || 0) + " / " + money(a.profit_target);
    } else { if ($("#barTgt")) $("#barTgt").style.width = "0%"; if ($("#barTgtTxt")) $("#barTgtTxt").textContent = "—"; }
    // Daily Loss — limit (per-day usage isn't tracked in state; show the limit or No limit)
    if (a.daily_loss) { if ($("#barDaily")) $("#barDaily").style.width = "0%"; if ($("#barDailyTxt")) $("#barDailyTxt").textContent = "limit " + money(a.daily_loss); }
    else { if ($("#barDaily")) $("#barDaily").style.width = "0%"; if ($("#barDailyTxt")) $("#barDailyTxt").textContent = "No limit"; }
    const dot = $("#tapePayout");
    if (dot) dot.className = "dot " + (a.breached ? "bad" : a.eligible ? "ok" : "no");
    const tl = $("#tapeLive"); if (tl) tl.style.display = state && state.live ? "" : "none";
  }

  // ---------- timeframe bar ----------
  const TFS = ["30s", "1m", "2m", "3m", "5m", "15m", "30m", "1h", "4h", "D", "W", "M"];
  const LIVE_TFS = ["1m", "2m", "3m", "5m", "15m", "30m", "1h", "4h", "D"];
  function renderTfbar() {
    const el = $("#tfbar"); if (!el || !state) return;
    const tfs = state.live ? LIVE_TFS : TFS;
    el.innerHTML = tfs.map(tf => `<button class="tf ${tf === state.timeframe ? "on" : ""}" data-tf="${tf}">${tf}</button>`).join("");
    $$("#tfbar .tf").forEach(b => b.onclick = async () => {
      stopPlay();
      try { state = await api("/api/timeframe", "POST", { timeframe: b.dataset.tf }); renderDesk(); }
      catch (e) { alert(e.message); }
    });
  }

  // ---------- account dashboard (own tab) ----------
  let _acctCache = null, _acctCacheT = 0;
  async function renderAccount() {
    const el = $("#acctDash"); if (!el) return;
    if (!state) { el.innerHTML = `<div class="panel empty">Start a live session to see your account.</div>`; return; }
    const a = state.account, lc = state.lifecycle;
    const phaseLabel = { eval: "Evaluation", funded: "Funded", breached: "Breached", climb: "Ascent", cashed: "Cashed out" };
    const phase = lc ? (phaseLabel[lc.phase] || lc.phase) : "";
    const openPnl = state.position ? state.position.open_pnl : 0;
    const liveEq = a.equity + openPnl;                       // equity incl. open position
    const pnl = liveEq - a.start_equity;
    const prog = a.profit_target ? Math.max(0, Math.min(1, pnl / a.profit_target)) : 0;
    const chip = phase ? `<span class="lc-chip ${lc.phase === "breached" ? "bad" : (lc.phase === "funded" || lc.phase === "cashed" ? "ok" : "")}">${phase}</span>` : "";
    const stat = (k, v, c) => `<div class="stat"><div class="k">${k}</div><div class="v num ${c || ""}">${v}</div></div>`;
    el.innerHTML = `
      <div class="acct-hero">
        <div class="ah-top"><span class="acct-dot ${acctStatus()}"></span><span class="ah-name">${$("#acctName").textContent || "Account"}</span>${chip}${state.position ? `<span class="ah-open">open P&L ${money(openPnl)}</span>` : ""}</div>
        <div class="ah-eq num ${cls(pnl)}">${money(liveEq)}</div>
        <div class="ah-sub num ${cls(pnl)}">${pnl >= 0 ? "+" : ""}${money(pnl)}${a.profit_target ? ` · ${Math.round(prog * 100)}% to target` : ""}</div>
        ${a.profit_target ? `<div class="lc-bar"><div style="width:${prog * 100}%"></div></div>` : ""}
      </div>
      <div class="stat-row" style="grid-template-columns:repeat(4,1fr)">
        ${stat("Floor · " + (a.trailing ? "trailing" : "static"), money(a.floor))}
        ${stat("Room to floor", money(a.room_to_floor - (openPnl < 0 ? -openPnl : 0)), (a.room_to_floor + Math.min(0, openPnl)) < 0 ? "down" : "")}
        ${stat("Target", a.profit_target ? money(a.start_equity + a.profit_target) : "—")}
        ${stat("Payout", a.eligible ? "eligible" : "not yet", a.eligible ? "up" : "")}
      </div>
      <p class="note-inline faint">Open P&amp;L counts toward your floor and target — hit the floor and the position is force-closed and the account fails; hit the target and it passes.</p>
      <div id="acctTableWrap"></div>`;
    if (Date.now() - _acctCacheT > 2000) { try { _acctCache = await api("/api/accounts"); _acctCacheT = Date.now(); } catch (e) {} }
    const accts = _acctCache ? _acctCache.accounts : [];
    const rows = accts.map(x => `<tr data-sw="${x.id}" class="${x.current ? "cur" : ""}">
      <td><span class="acct-dot ${x.status}"></span>${x.label}${x.current ? ' <span class="faint">· current</span>' : ""}</td>
      <td class="dim">${x.market || ""}</td><td class="num">${money(x.equity)}</td>
      <td class="num ${x.pnl >= 0 ? "up" : "down"}">${x.pnl >= 0 ? "+" : ""}${money(x.pnl)}</td>
      <td><span class="lc-chip ${x.status === "failed" ? "bad" : x.status === "funded" ? "ok" : ""}">${x.status}</span></td>
      <td class="dim">${x.created ? new Date(x.created * 1000).toISOString().slice(0, 10) : ""}</td></tr>`).join("");
    $("#acctTableWrap").innerHTML = `<h4 style="margin:22px 0 10px">All accounts</h4>
      <table class="acct-table"><thead><tr><th>Account</th><th>Market</th><th>Equity</th><th>P&amp;L</th><th>Status</th><th>Created</th></tr></thead>
      <tbody>${rows || '<tr><td colspan="6" class="empty">No accounts yet.</td></tr>'}</tbody></table>`;
    $$(".acct-table tr[data-sw]").forEach(r => r.onclick = async () => {
      if (r.classList.contains("cur")) return;
      try { state = await api("/api/account/switch", "POST", { id: r.dataset.sw }); renderDesk(); const d = document.querySelector('.navitem[data-view="desk"]'); if (d) d.click(); }
      catch (e) { alert(e.message); }
    });
  }

  // ---------- drawer ----------
  function openDrawer(html) { $("#drawer").innerHTML = html; $("#drawer").classList.add("on"); $("#scrim").classList.add("on"); }
  function closeDrawer() { $("#drawer").classList.remove("on"); $("#scrim").classList.remove("on"); }
  $("#scrim").onclick = closeDrawer;

  // ---------- journal ----------
  if ($("#clearHist")) $("#clearHist").onclick = async () => {
    if (!confirm("Delete all trade history? This clears your journal, analytics, calendar and year. It can't be undone.")) return;
    try { await api("/api/journal", "DELETE"); loadJournal(); } catch (e) { alert(e.message); }
  };
  async function loadJournal() {
    await fillAcctSelect("jAcct", loadJournal);
    const q = new URLSearchParams();
    if ($("#fSide").value) q.set("side", $("#fSide").value);
    if ($("#fResult").value) q.set("result", $("#fResult").value);
    if ($("#fGrade").value) q.set("grade", $("#fGrade").value);
    if ($("#jAcct") && $("#jAcct").value) q.set("account_id", $("#jAcct").value);
    const all = (await api("/api/journal")).trades;
    const filtered = filterClient(all, q);
    const tb = $("#jtable tbody"); tb.innerHTML = "";
    if (!filtered.length) { tb.innerHTML = `<tr><td colspan="9" class="empty">No trades match. Paper-trade on the desk to fill this in.</td></tr>`; return; }
    filtered.slice().reverse().forEach(t => {
      const tr = document.createElement("tr");
      const thumb = t.screenshot ? `<img class="thumb" src="/api/journal/screenshot?f=${encodeURIComponent(t.screenshot)}" alt="">` : `<div class="thumb-none">+</div>`;
      tr.innerHTML = `<td>${thumb}</td><td class="num">${new Date(t.close_time * 1000).toISOString().slice(5, 16).replace("T", " ")}</td>
        <td>${t.imported ? "import" : (state ? state.market : "NAS100")}</td><td class="${t.side === "long" ? "up" : "down"}">${t.side}</td>
        <td class="num ${cls(t.r_multiple)}">${(+t.r_multiple).toFixed(2)}</td><td class="num ${cls(t.pnl)}">${money(t.pnl)}</td>
        <td class="dim">${t.reason}</td><td>${t.grade ? `<span class="gradeBadge">${t.grade}</span>` : "—"}</td>
        <td class="dim">${(t.setup_tags || []).join(", ")}</td>`;
      tr.onclick = () => annotateDrawer(t);
      tb.appendChild(tr);
    });
  }
  ["#fSide", "#fResult", "#fGrade"].forEach(s => $(s).onchange = loadJournal);
  function filterClient(all, q) {
    const acct = q.get("account_id");
    return all.filter(t =>
      (!acct || acct === "all" || String(t.account_id || "") === acct) &&
      (!q.get("side") || t.side === q.get("side")) &&
      (!q.get("grade") || t.grade === q.get("grade")) &&
      (!q.get("result") || (q.get("result") === "win" ? t.pnl > 0 : t.pnl < 0)));
  }
  // account filter dropdowns (journal / calendar / analytics)
  async function acctOptions(sel) {
    try { if (Date.now() - _acctCacheT > 2000) { _acctCache = await api("/api/accounts"); _acctCacheT = Date.now(); } } catch (e) {}
    const accts = _acctCache ? _acctCache.accounts : [];
    return `<option value="all"${sel === "all" || !sel ? " selected" : ""}>All accounts</option>` +
      accts.map(a => `<option value="${a.id}"${sel === a.id ? " selected" : ""}>${a.label}${a.status !== "active" ? " (" + a.status + ")" : ""}</option>`).join("");
  }
  async function fillAcctSelect(id, onchange) {
    const el = $("#" + id); if (!el) return;
    const cur = el.value;
    el.innerHTML = await acctOptions(cur || "all");
    if (!el._wired) { el.onchange = onchange; el._wired = true; }
  }
  function annotateDrawer(t) {
    const chips = (arr, chosen) => arr.map(x => `<span class="chip" data-v="${x}">${x}</span>`).join("");
    openDrawer(`
      <div class="vh"><h3>${t.side} · <span class="num ${cls(t.r_multiple)}">${(+t.r_multiple).toFixed(2)}R</span> · <span class="num ${cls(t.pnl)}">${money(t.pnl)}</span></h3></div>
      <p class="dim num">MAE ${t.mae_r}R · MFE ${t.mfe_r}R · kept ${Math.round((t.pct_of_best_kept || 0) * 100)}% · ${t.reason}</p>
      <label>Grade</label><div id="dg">${GRADES.map(g => `<span class="chip grade" data-g="${g}">${g}</span>`).join("")}</div>
      <label>Playbook</label><select id="dpb"><option value="">—</option>${playbooks.map(p => `<option value="${p.id}">${p.name}</option>`).join("")}</select>
      <label>Setup</label><div id="ds">${chips(SETUPS)}</div>
      <label>Mistakes</label><div id="dm">${chips(MISTAKES)}</div>
      <label>Note</label><textarea id="dn" rows="3">${t.note || ""}</textarea>
      <label>Chart screenshot</label>
      <label class="dropzone" for="dshot" id="dshotLabel">${t.screenshot ? "Replace screenshot" : "Click to attach a chart screenshot"}</label>
      <input id="dshot" type="file" accept="image/*" style="display:none">
      <img class="shot-prev" id="dshotPrev" ${t.screenshot ? `src="/api/journal/screenshot?f=${encodeURIComponent(t.screenshot)}&v=${Date.now()}"` : 'style="display:none"'}>
      <div style="display:flex;gap:8px;margin-top:14px"><button class="btn ghost" id="dcancel">Close</button><button class="btn brass" id="dsave" style="flex:1">Save</button></div>`);
    let grade = t.grade || null;
    const setup = new Set(t.setup_tags || []), mis = new Set(t.mistake_tags || []);
    $("#dpb").value = t.playbook_id || "";
    $$("#dg .chip").forEach(c => { if (c.dataset.g === grade) c.classList.add("on"); c.onclick = () => { $$("#dg .chip").forEach(x => x.classList.remove("on")); c.classList.add("on"); grade = c.dataset.g; }; });
    const toggle = (set) => c => { c.onclick = () => { c.classList.toggle("on"); const v = c.dataset.v; set.has(v) ? set.delete(v) : set.add(v); }; if (set.has(c.dataset.v)) c.classList.add("on"); };
    $$("#ds .chip").forEach(toggle(setup)); $$("#dm .chip").forEach(toggle(mis));
    $("#dshot").onchange = async e => {
      const f = e.target.files[0]; if (!f) return;
      const fd = new FormData(); fd.append("id", t.id); fd.append("file", f);
      try {
        const r = await api("/api/journal/screenshot", "POST", undefined, fd);
        t.screenshot = r.screenshot;
        const prev = $("#dshotPrev");
        prev.src = `/api/journal/screenshot?f=${encodeURIComponent(r.screenshot)}&v=${Date.now()}`;
        prev.style.display = "block";
        $("#dshotLabel").textContent = "Replace screenshot";
      } catch (err) { alert(err.message); }
    };
    $("#dcancel").onclick = () => { closeDrawer(); loadJournal(); };
    $("#dsave").onclick = async () => {
      await api("/api/journal/annotate", "POST", { id: t.id, grade, playbook_id: $("#dpb").value || null, setup_tags: [...setup], mistake_tags: [...mis], note: $("#dn").value });
      closeDrawer(); loadJournal();
    };
  }

  // ---------- calendar ----------
  async function loadCalendar() {
    await fillAcctSelect("cAcct", loadCalendar);
    const acct = $("#cAcct") && $("#cAcct").value;
    const cal = await api("/api/calendar" + (acct && acct !== "all" ? "?account_id=" + acct : ""));
    // live app → default to the present month (not an old/epoch trade date)
    if (!calMonth) calMonth = new Date();
    calMonth = new Date(Date.UTC(calMonth.getUTCFullYear(), calMonth.getUTCMonth(), 1));
    renderCalendar(cal);
  }
  $("#calPrev").onclick = () => { calMonth.setUTCMonth(calMonth.getUTCMonth() - 1); loadCalendar(); };
  $("#calNext").onclick = () => { calMonth.setUTCMonth(calMonth.getUTCMonth() + 1); loadCalendar(); };
  function renderCalendar(cal) {
    const y = calMonth.getUTCFullYear(), m = calMonth.getUTCMonth();
    $("#calLabel").textContent = calMonth.toLocaleDateString(undefined, { month: "long", year: "numeric", timeZone: "UTC" });
    const first = new Date(Date.UTC(y, m, 1)).getUTCDay();
    const days = new Date(Date.UTC(y, m + 1, 0)).getUTCDate();
    let html = `<div class="cal">` + ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"].map(d => `<div class="dow">${d}</div>`).join("");
    for (let i = 0; i < first; i++) html += `<div class="cell empty"></div>`;
    for (let d = 1; d <= days; d++) {
      const iso = `${y}-${String(m + 1).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
      const e = cal[iso];
      const k = e ? (e.pnl > 0 ? "win" : e.pnl < 0 ? "loss" : "") : "";
      html += `<div class="cell ${k}" data-d="${iso}"><div class="d">${d}</div>${e ? `<div class="pnl num ${cls(e.pnl)}">${money(e.pnl)}</div><div class="ct">${e.count} trade${e.count > 1 ? "s" : ""}</div>` : ""}</div>`;
    }
    html += `</div>`;
    $("#calWrap").innerHTML = html;
    $$("#calWrap .cell[data-d]").forEach(c => c.onclick = () => dayDrawer(c.dataset.d));
  }
  async function dayDrawer(iso) {
    const all = (await api("/api/journal")).trades.filter(t => new Date(t.close_time * 1000).toISOString().slice(0, 10) === iso);
    if (!all.length) return;
    const rows = all.map(t => `<div class="hud"><div class="r"><span class="k">${t.side} ${new Date(t.close_time * 1000).toISOString().slice(11, 16)}</span><span class="v num ${cls(t.pnl)}">${money(t.pnl)} · ${(+t.r_multiple).toFixed(2)}R</span></div></div>`).join('<div class="sep"></div>');
    const pnl = all.reduce((s, t) => s + t.pnl, 0);
    openDrawer(`<div class="vh"><h3>${iso}</h3></div><p class="dim num ${cls(pnl)}">${all.length} trades · ${money(pnl)}</p>${rows}<button class="btn ghost" style="margin-top:14px" onclick="document.getElementById('scrim').click()">Close</button>`);
  }

  // ---------- analytics (MFP-style) ----------
  let anAcct = "all";
  function wireAnAcct() { if ($("#aAcct")) $("#aAcct").onchange = () => { anAcct = $("#aAcct").value; loadAnalytics(); }; }
  async function loadAnalytics() {
    const acct = anAcct || "all";
    const [r, jr] = [await api("/api/review" + (acct !== "all" ? "?account_id=" + acct : "")), await api("/api/journal")];
    const el = $("#analyticsBody");
    const head = `<div class="masthead"><h2>Analytics</h2><span class="sub">${r.count || 0} trades · deeper than the built-in journal</span><div class="spacer"></div><select id="aAcct" style="width:auto">${await acctOptions(acct)}</select></div>`;
    if (!r.count) { el.innerHTML = head + `<div class="panel empty">Paper-trade on the desk — win rate, expectancy, drawdown and where you leak show up here.</div>`; wireAnAcct(); return; }
    const start = state ? state.account.start_equity : null;
    const netPct = start ? (r.total_pnl / start * 100) : null;
    const ddPct = start ? (r.max_drawdown / start * 100) : null;
    const sd = r.side_detail || { long: {}, short: {} };
    const m = (k, v, c) => `<div class="m"><div class="k">${k}</div><div class="v num ${c || ""}">${v}</div></div>`;
    const gc = (title, pct, cl, cv, cvc, foot) => `
      <div class="gcard"><h4 style="margin-bottom:14px">${title}</h4>
        <div class="gauge-wrap">${gaugeSvg(pct)}
          <div class="center"><div class="gl">${cl}</div><div class="gv num ${cvc || ""}">${cv}</div></div></div>
        <div class="gc-foot">${foot}</div></div>`;
    const fcell = (k, v, c) => `<div><div class="k">${k}</div><div class="v num ${c || ""}">${v}</div></div>`;

    el.innerHTML = head + `
      <div class="a-top">
        <div class="panel">
          <h4>Net Profit</h4>
          <div class="np num ${cls(r.total_pnl)}" style="margin-top:12px">${r.total_pnl >= 0 ? "+" : ""}${money(r.total_pnl)}</div>
          <div class="np-sub">${netPct != null ? (netPct >= 0 ? "+" : "") + netPct.toFixed(1) + "% · from " + money(start) : "cumulative P&L"}</div>
          <div class="mfp-metrics">
            ${m("Profit Factor", r.profit_factor ?? "—")}
            ${m("Net Win Rate", Math.round(r.win_rate * 100) + "%")}
            ${m("Total Trades", r.count)}
            ${m("Expectancy", (r.expectancy_cash >= 0 ? "+" : "") + money(r.expectancy_cash), cls(r.expectancy_cash))}
            ${m("Max Drawdown", ddPct != null ? ddPct.toFixed(1) + "%" : money(r.max_drawdown), "down")}
            ${m("Expectancy R", (r.expectancy_r != null ? (r.expectancy_r >= 0 ? "+" : "") + r.expectancy_r.toFixed(2) + "R" : "—"), cls(r.expectancy_r || 0))}
          </div>
        </div>
        <div class="panel"><h4 style="margin-bottom:14px">Where your edge is</h4>${edgeHtml(computeLeaks(r, jr.trades), computeEdges(r))}</div>
      </div>

      <div class="panel" style="margin-top:20px">
        <h4>Equity curve</h4><p class="psub">Cumulative realized P&amp;L from your starting balance</p>
        ${equitySvg(r.equity_curve, start)}
      </div>

      <div class="gauges">
        ${gc("Short Analysis", sd.short.win_rate || 0, "Net P&L", money(sd.short.pnl || 0), cls(sd.short.pnl || 0),
          fcell("Wins", sd.short.wins || 0, "up") + fcell("Net Win Rate", Math.round((sd.short.win_rate || 0) * 100) + "%") + fcell("Losses", sd.short.losses || 0, "down"))}
        ${gc("Overall Profitability", r.win_rate, "Total Trades", r.count, "",
          fcell("Net Win Rate", Math.round(r.win_rate * 100) + "%") + fcell("Wins", r.win_count, "up") + fcell("Losses", r.loss_count, "down"))}
        ${gc("Long Analysis", sd.long.win_rate || 0, "Net P&L", money(sd.long.pnl || 0), cls(sd.long.pnl || 0),
          fcell("Wins", sd.long.wins || 0, "up") + fcell("Net Win Rate", Math.round((sd.long.win_rate || 0) * 100) + "%") + fcell("Losses", sd.long.losses || 0, "down"))}
      </div>

      <div class="a-grid2">
        <div class="panel"><h4>Drawdown</h4><p class="psub">Distance below equity high</p>
          <div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:8px">
            <span class="dim">Max Drawdown</span><span class="num down">-${money(r.max_drawdown)}${ddPct != null ? " (-" + ddPct.toFixed(1) + "%)" : ""}</span></div>
          ${drawdownSvg(r.equity_curve)}</div>
        <div class="panel"><h4>Daily P&amp;L</h4><p class="psub">Realized, per trading day</p>${dailyBars(r.daily_pnl)}</div>
      </div>

      <div class="statgrid" style="margin-top:20px">
        <div class="cell"><div class="k">Gross Profit</div><div class="v num up">+${money(r.gross_profit)}</div><div class="s">${r.win_count} winning trades</div></div>
        <div class="cell"><div class="k">Gross Loss</div><div class="v num down">${money(r.gross_loss)}</div><div class="s">${r.loss_count} losing trades</div></div>
        <div class="cell"><div class="k">Average Winning Trade</div><div class="v num up">+${money(r.avg_win_cash)}</div><div class="s">Largest +${money(r.largest_win)}</div></div>
        <div class="cell"><div class="k">Average Losing Trade</div><div class="v num down">${money(r.avg_loss_cash)}</div><div class="s">Largest ${money(r.largest_loss)}</div></div>
        <div class="cell"><div class="k">Sharpe Ratio</div><div class="v num">${r.sharpe ?? "—"}</div><div class="s">Daily returns, annualized</div></div>
        <div class="cell"><div class="k">Recovery Factor</div><div class="v num">${r.recovery_factor ?? "—"}</div><div class="s">Net profit ÷ max drawdown</div></div>
        <div class="cell"><div class="k">Profitable Days</div><div class="v num">${r.trading_days ? Math.round(r.profitable_days / r.trading_days * 100) : 0}%</div><div class="s">${r.profitable_days} / ${r.trading_days} · Trading Days</div></div>
        <div class="cell"><div class="k">Consecutive Wins</div><div class="v num">${r.longest_win}</div><div class="s">Longest loss streak ${r.longest_loss}</div></div>
      </div>

      <div class="a-grid2" style="margin-top:20px">
        <div class="panel"><h4 style="margin-bottom:12px">R distribution</h4>${histogram(r.distribution)}</div>
        <div class="panel"><h4 style="margin-bottom:12px">R by setup</h4>${barsR(r.by_setup)}</div>
        <div class="panel"><h4 style="margin-bottom:12px">R by session hour · UTC</h4>${barsR(r.by_hour)}</div>
        <div class="panel"><h4 style="margin-bottom:12px">R by side</h4>${barsR(r.by_side)}</div>
      </div>`;
    wireAnAcct();
  }
  function gaugeSvg(pct) {
    pct = Math.max(0, Math.min(1, pct || 0));
    const cx = 100, cy = 100, r = 78, sw = 10;
    const pt = a => `${(cx + r * Math.cos(a * Math.PI / 180)).toFixed(1)} ${(cy - r * Math.sin(a * Math.PI / 180)).toFixed(1)}`;
    const split = 180 - 180 * pct;
    const arc = (a0, a1) => `M ${pt(a0)} A ${r} ${r} 0 0 1 ${pt(a1)}`;
    // win (green) vs loss (red) split over a faint track; thin, rounded, with a small gap
    return `<svg viewBox="0 0 200 112" width="100%" height="128" style="display:block">
      <path d="${arc(180, 0)}" fill="none" stroke="var(--rule)" stroke-width="${sw + 2}" stroke-linecap="round"/>
      <path d="${arc(split, 0)}" fill="none" stroke="var(--down)" stroke-width="${sw}" stroke-linecap="round"/>
      <path d="${arc(180, split)}" fill="none" stroke="var(--up)" stroke-width="${sw}" stroke-linecap="round"/></svg>`;
  }
  function dailyBars(daily) {
    if (!daily || !daily.length) return `<p class="faint">No closed days yet.</p>`;
    const w = 600, h = 150, mid = h / 2, n = daily.length;
    const maxAbs = Math.max(...daily.map(d => Math.abs(d[1])), 1);
    const bw = Math.max(4, Math.min(34, (w / n) * 0.6));
    const gap = w / n;
    const bars = daily.map((d, i) => {
      const x = i * gap + (gap - bw) / 2;
      const bh = Math.abs(d[1]) / maxAbs * (mid - 8);
      const y = d[1] >= 0 ? mid - bh : mid;
      return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(1, bh).toFixed(1)}" rx="2" fill="${d[1] >= 0 ? "var(--up)" : "var(--down)"}"/>`;
    }).join("");
    return `<svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}" preserveAspectRatio="none">
      <line x1="0" y1="${mid}" x2="${w}" y2="${mid}" stroke="var(--rule2)"/>${bars}</svg>`;
  }
  function drawdownSvg(curve) {
    if (!curve || !curve.length) return "";
    let peak = curve[0]; const dd = curve.map(v => { peak = Math.max(peak, v); return v - peak; });
    const w = 560, h = 150, padX = 6, padY = 8;
    const lo = Math.min(-1, ...dd), hi = 0;
    const x = i => padX + i * (w - 2 * padX) / Math.max(1, dd.length - 1);
    const y = v => padY + (hi - v) / ((hi - lo) || 1) * (h - 2 * padY);
    const line = dd.map((v, i) => (i ? "L" : "M") + x(i).toFixed(1) + " " + y(v).toFixed(1)).join(" ");
    const area = `M ${x(0)} ${y(0)} ` + dd.map((v, i) => "L" + x(i).toFixed(1) + " " + y(v).toFixed(1)).join(" ") + ` L ${x(dd.length - 1)} ${y(0)} Z`;
    return `<svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}" preserveAspectRatio="none">
      <defs><linearGradient id="ddf" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="var(--down)" stop-opacity="0.25"/><stop offset="1" stop-color="var(--down)" stop-opacity="0.02"/></linearGradient></defs>
      <line x1="${padX}" y1="${y(0)}" x2="${w - padX}" y2="${y(0)}" stroke="var(--rule2)"/>
      <path d="${area}" fill="url(#ddf)"/>
      <path d="${line}" fill="none" stroke="var(--down)" stroke-width="2" stroke-linejoin="round"/></svg>`;
  }
  function computeLeaks(r, trades) {
    const out = [];
    // one trade undoing the book
    if (r.total_pnl > 0 && Math.abs(r.largest_loss) >= 0.5 * r.total_pnl)
      out.push({ sev: Math.abs(r.largest_loss) / Math.max(1, r.total_pnl), title: "One loss is undoing your book", detail: `Your largest loss (${money(r.largest_loss)}) is ${Math.round(Math.abs(r.largest_loss) / r.total_pnl * 100)}% of your net profit.` });
    // worst setup
    const worstSetup = Object.entries(r.by_setup || {}).sort((a, b) => a[1] - b[1])[0];
    if (worstSetup && worstSetup[1] < -0.5) out.push({ sev: -worstSetup[1], title: `"${worstSetup[0]}" is bleeding`, detail: `Your ${worstSetup[0]} trades are ${worstSetup[1].toFixed(1)}R overall.` });
    // worse side
    const sides = r.by_side || {}; const worstSide = Object.entries(sides).sort((a, b) => a[1] - b[1])[0];
    if (worstSide && worstSide[1] < -0.5) out.push({ sev: -worstSide[1], title: `Your ${worstSide[0]}s don't work`, detail: `${worstSide[0]} trades net ${worstSide[1].toFixed(1)}R. The other side carries you.` });
    // giving winners back
    if (r.avg_pct_kept < 0.45) out.push({ sev: (0.45 - r.avg_pct_kept) * 4, title: "You give winners back", detail: `You keep only ${Math.round(r.avg_pct_kept * 100)}% of the best move your trades offer.` });
    // size up after a loss
    const seq = [...trades].sort((a, b) => a.close_time - b.close_time);
    const avg = seq.reduce((s, t) => s + t.size, 0) / (seq.length || 1);
    const after = seq.filter((t, i) => i > 0 && seq[i - 1].pnl < 0);
    if (after.length >= 3) {
      const aAvg = after.reduce((s, t) => s + t.size, 0) / after.length;
      if (aAvg / avg >= 1.3) out.push({ sev: aAvg / avg, title: "You size up after losses", detail: `Your size after a loss is ${(aAvg / avg).toFixed(1)}× your average — classic revenge risk.` });
    }
    return out.sort((a, b) => b.sev - a.sev).slice(0, 3);
  }
  function leaksHtml(leaks) {
    if (!leaks.length) return `<p class="faint">Nothing glaring yet — keep logging and this sharpens.</p>`;
    return `<div class="leaks">` + leaks.map((l, i) => `<div class="leak"><div class="n">${i + 1}</div><div><div class="t">${l.title}</div><div class="d">${l.detail}</div></div></div>`).join("") + `</div>`;
  }
  function computeEdges(r) {
    const out = [];
    const r1 = v => (v >= 0 ? "+" : "") + v.toFixed(1) + "R";
    const bestSetup = Object.entries(r.by_setup || {}).sort((a, b) => b[1] - a[1])[0];
    if (bestSetup && bestSetup[1] > 0.3) out.push({ t: `"${bestSetup[0]}" is carrying you`, d: `Your ${bestSetup[0]} trades run ${r1(bestSetup[1])} overall — lean into it.` });
    const sides = r.by_side || {}; const bestSide = Object.entries(sides).sort((a, b) => b[1] - a[1])[0];
    if (bestSide && bestSide[1] > 0.3) out.push({ t: `Your ${bestSide[0]}s work`, d: `${bestSide[0]} trades net ${r1(bestSide[1])}.` });
    const bestHour = Object.entries(r.by_hour || {}).sort((a, b) => b[1] - a[1])[0];
    if (bestHour && bestHour[1] > 0.3) out.push({ t: `${String(bestHour[0]).padStart(2, "0")}:00 UTC is your window`, d: `Trades in that hour run ${r1(bestHour[1])}.` });
    if (r.avg_pct_kept >= 0.6) out.push({ t: "You hold your winners", d: `You keep ${Math.round(r.avg_pct_kept * 100)}% of the best move on offer.` });
    return out.slice(0, 3);
  }
  function edgeHtml(leaks, edges) {
    let html = "";
    if (leaks.length) html += `<div class="edge-h down">Costing you</div><div class="leaks">` +
      leaks.map((l, i) => `<div class="leak"><div class="n">${i + 1}</div><div><div class="t">${l.title}</div><div class="d">${l.detail}</div></div></div>`).join("") + `</div>`;
    if (edges.length) html += `<div class="edge-h up" style="margin-top:${leaks.length ? "18px" : "0"}">Working for you</div><div class="leaks">` +
      edges.map(e => `<div class="leak"><div class="n up">+</div><div><div class="t">${e.t}</div><div class="d">${e.d}</div></div></div>`).join("") + `</div>`;
    if (!html) html = `<p class="faint">Nothing glaring yet — keep logging and this sharpens.</p>`;
    return html;
  }
  function equitySvg(curve, start) {
    if (!curve || !curve.length) return "";
    const w = 1180, h = 260, padX = 2, padY = 16;
    const lo = Math.min(0, ...curve), hi = Math.max(0, ...curve);
    const peak = Math.max(...curve), trough = Math.min(...curve);
    const x = i => padX + i * (w - 2 * padX) / Math.max(1, curve.length - 1);
    const y = v => padY + (hi - v) / ((hi - lo) || 1) * (h - 2 * padY);
    const line = curve.map((v, i) => (i ? "L" : "M") + x(i).toFixed(1) + " " + y(v).toFixed(1)).join(" ");
    const area = `M ${x(0)} ${y(0)} ` + curve.map((v, i) => "L" + x(i).toFixed(1) + " " + y(v).toFixed(1)).join(" ") + ` L ${x(curve.length - 1)} ${y(0)} Z`;
    const last = curve[curve.length - 1], col = last >= 0 ? "var(--up)" : "var(--down)";
    // 4 faint gridlines across the value range
    let grid = "";
    for (let k = 1; k <= 3; k++) { const gy = padY + (h - 2 * padY) * k / 4; grid += `<line x1="0" y1="${gy.toFixed(1)}" x2="${w}" y2="${gy.toFixed(1)}" stroke="var(--rule)" stroke-width="1"/>`; }
    const sv = v => (v >= 0 ? "+" : "") + money(v);
    const readout = `<div style="display:flex;gap:18px;margin-bottom:10px;font-size:12px;color:var(--faint)">
      <span>Peak <b class="num up">${sv(peak)}</b></span>
      <span>Trough <b class="num ${trough < 0 ? "down" : "dim"}">${sv(trough)}</b></span>
      <span>Now <b class="num ${cls(last)}">${sv(last)}</b></span></div>`;
    return readout + `<svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}" preserveAspectRatio="none" style="display:block">
      <defs><linearGradient id="eqf" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="${col}" stop-opacity="0.22"/><stop offset="1" stop-color="${col}" stop-opacity="0.01"/></linearGradient></defs>
      ${grid}
      <line x1="0" y1="${y(0)}" x2="${w}" y2="${y(0)}" stroke="var(--rule3)" stroke-dasharray="5 4"/>
      <path d="${area}" fill="url(#eqf)"/>
      <path d="${line}" fill="none" stroke="${col}" stroke-width="2" stroke-linejoin="round" vector-effect="non-scaling-stroke"/></svg>`;
  }
  function histogram(dist) {
    const keys = Object.keys(dist); const max = Math.max(1, ...Object.values(dist));
    return `<div class="hist">` + keys.map(k => `<div class="col"><div class="bar" style="height:${dist[k] / max * 100}%"></div><div class="lab">${k}</div><div class="lab num">${dist[k]}</div></div>`).join("") + `</div>`;
  }
  function barsR(obj) {
    const keys = Object.keys(obj); if (!keys.length) return `<p class="faint">No data.</p>`;
    const max = Math.max(...keys.map(k => Math.abs(obj[k])), 0.001);
    return `<div class="bars">` + keys.map(k => `<div class="b"><span class="lab">${k}</span><div class="bar ${obj[k] < 0 ? "neg" : ""}" style="width:${Math.abs(obj[k]) / max * 160}px"></div><span class="val num">${(obj[k] >= 0 ? "+" : "") + (+obj[k]).toFixed(1)}R</span></div>`).join("") + `</div>`;
  }

  // ---------- playbooks ----------
  async function loadPlaybooks() {
    const r = await api("/api/playbooks"); playbooks = r.playbooks;
    const el = $("#playbookList");
    if (!playbooks.length) { el.innerHTML = `<div class="panel empty">No playbooks yet. Define the setups you actually trade, then tag trades to them.</div>`; return; }
    el.innerHTML = playbooks.map(p => {
      const s = p.stats;
      const stat = s && s.count ? `<span class="dim num">${s.count} trades · ${Math.round(s.win_rate * 100)}% · ${s.total_r}R · PF ${s.profit_factor ?? "—"}</span>` : `<span class="faint">no tagged trades yet</span>`;
      const shots = (p.shots && p.shots.length)
        ? `<div class="shot-gallery">${p.shots.map(f => `<img class="shot-thumb" src="/api/journal/screenshot?f=${encodeURIComponent(f)}" alt="setup">`).join("")}</div>` : "";
      return `<div class="panel" style="margin-bottom:12px"><div class="vh" style="margin:0"><h3>${p.name}</h3><div class="spacer" style="flex:1"></div>${stat}
        <button class="btn sm" data-edit="${p.id}">Edit</button></div>
        ${p.rules ? `<p class="dim" style="margin:8px 0 0">${p.rules}</p>` : ""}
        ${(p.checklist && p.checklist.length) ? `<div style="margin-top:8px">${p.checklist.map(c => `<span class="chip">${c}</span>`).join("")}</div>` : ""}
        ${shots}</div>`;
    }).join("");
    $$("#playbookList [data-edit]").forEach(b => b.onclick = () => playbookDrawer(playbooks.find(p => p.id === b.dataset.edit)));
  }
  $("#newPlaybook").onclick = () => playbookDrawer(null);
  function playbookDrawer(p) {
    p = p || { name: "", rules: "", checklist: [] };
    const shotsBlock = p.id ? `
      <label>Setup screenshots <span class="faint">reference charts for this setup</span></label>
      <div class="shot-gallery" id="pbShots">${(p.shots || []).map(f => `<div class="shot-cell"><img src="/api/journal/screenshot?f=${encodeURIComponent(f)}" alt=""><button class="shot-x" data-f="${f}">×</button></div>`).join("")}</div>
      <label class="dropzone" for="pbShot">Click to add a setup screenshot</label>
      <input id="pbShot" type="file" accept="image/*" style="display:none">` : `<p class="note-inline">Save the playbook first, then you can attach setup screenshots.</p>`;
    openDrawer(`<div class="vh"><h3>${p.id ? "Edit playbook" : "New playbook"}</h3></div>
      <label>Name</label><input id="pbName" value="${p.name || ""}">
      <label>Rules — what makes this a valid setup</label><textarea id="pbRules" rows="4">${p.rules || ""}</textarea>
      <label>Checklist (comma-separated)</label><input id="pbCheck" value="${(p.checklist || []).join(", ")}">
      ${shotsBlock}
      <div style="display:flex;gap:8px;margin-top:16px">
        ${p.id ? `<button class="btn ghost down" id="pbDel">Delete</button>` : ""}
        <div class="spacer" style="flex:1"></div>
        <button class="btn ghost" id="pbCancel">Cancel</button>
        <button class="btn brass" id="pbSave">Save</button></div>`);
    $("#pbCancel").onclick = closeDrawer;
    if ($("#pbShot")) $("#pbShot").onchange = async e => {
      const f = e.target.files[0]; if (!f) return;
      const fd = new FormData(); fd.append("id", p.id); fd.append("file", f);
      try { await api("/api/playbooks/screenshot", "POST", undefined, fd); const fresh = (await api("/api/playbooks")).playbooks.find(x => x.id === p.id); playbookDrawer(fresh); loadPlaybooks(); }
      catch (err) { alert(err.message); }
    };
    $$("#pbShots .shot-x").forEach(b => b.onclick = async () => {
      await api(`/api/playbooks/screenshot?id=${p.id}&f=${encodeURIComponent(b.dataset.f)}`, "DELETE");
      const fresh = (await api("/api/playbooks")).playbooks.find(x => x.id === p.id); playbookDrawer(fresh); loadPlaybooks();
    });
    if ($("#pbDel")) $("#pbDel").onclick = async () => { await api("/api/playbooks", "DELETE", { id: p.id }); closeDrawer(); loadPlaybooks(); };
    $("#pbSave").onclick = async () => {
      const body = { id: p.id, name: $("#pbName").value.trim() || "Untitled", rules: $("#pbRules").value.trim(), checklist: $("#pbCheck").value.split(",").map(s => s.trim()).filter(Boolean) };
      await api("/api/playbooks", "POST", body); closeDrawer(); loadPlaybooks();
    };
  }

  // ---------- year in review ----------
  async function loadYear() {
    const trades = (await api("/api/journal")).trades;
    const years = [...new Set(trades.map(t => new Date((t.close_time || t.open_time) * 1000).getUTCFullYear()))].sort();
    if (yearN == null) yearN = new Date().getUTCFullYear();   // live app → current year
    renderYear(trades);
  }
  $("#yrPrev").onclick = () => { yearN--; loadYear(); };
  $("#yrNext").onclick = () => { yearN++; loadYear(); };
  function renderYear(allTrades) {
    $("#yrLabel").textContent = yearN;
    const ts = allTrades.filter(t => new Date((t.close_time || t.open_time) * 1000).getUTCFullYear() === yearN);
    const el = $("#yearBody");
    if (!ts.length) { el.innerHTML = `<div class="panel empty">No trades in ${yearN}. Paper-trade on the desk to fill the year.</div>`; return; }
    const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    const months = Array.from({ length: 12 }, () => ({ pnl: 0, n: 0, w: 0, days: new Set() }));
    let net = 0, wins = 0;
    ts.forEach(t => {
      const d = new Date((t.close_time || t.open_time) * 1000);
      const mo = months[d.getUTCMonth()];
      mo.pnl += t.pnl; mo.n++; if (t.pnl > 0) { mo.w++; wins++; }
      mo.days.add(d.toISOString().slice(0, 10)); net += t.pnl;
    });
    const activeDays = new Set(ts.map(t => new Date((t.close_time || t.open_time) * 1000).toISOString().slice(0, 10))).size;
    const withTrades = months.map((m, i) => ({ ...m, i })).filter(m => m.n);
    const best = withTrades.reduce((a, b) => b.pnl > a.pnl ? b : a, withTrades[0]);
    const worst = withTrades.reduce((a, b) => b.pnl < a.pnl ? b : a, withTrades[0]);
    const maxAbs = Math.max(...months.map(m => Math.abs(m.pnl)), 1);
    const stat = (k, v, c) => `<div class="stat"><div class="k">${k}</div><div class="v num ${c || ""}">${v}</div></div>`;
    const W = 720, H = 200, mid = 92, n = 12, gap = W / n, bw = gap * 0.46;
    const bars = `<svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}" preserveAspectRatio="none">
      <line x1="0" y1="${mid}" x2="${W}" y2="${mid}" stroke="var(--rule2)"/>` +
      months.map((m, i) => {
        const x = i * gap + (gap - bw) / 2;
        const h = Math.abs(m.pnl) / maxAbs * (mid - 14);
        const y = m.pnl >= 0 ? mid - h : mid;
        const rect = m.n ? `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(1, h).toFixed(1)}" rx="3" fill="${m.pnl >= 0 ? "var(--up)" : "var(--down)"}"/>` : "";
        return `${rect}<text x="${(i * gap + gap / 2).toFixed(1)}" y="${H - 6}" fill="var(--faint)" font-size="11" text-anchor="middle" font-family="var(--sans)">${MON[i]}</text>`;
      }).join("") + `</svg>`;
    const rows = withTrades.map(m => `<tr><td>${MON[m.i]}</td><td class="num ${cls(m.pnl)}">${money(m.pnl)}</td><td class="num">${m.n}</td><td class="num">${Math.round(m.w / m.n * 100)}%</td><td class="num dim">${m.days.size}</td></tr>`).join("");
    el.innerHTML = `
      <div class="stat-row">
        ${stat("Net P&L", (net >= 0 ? "+" : "") + money(net), cls(net))}
        ${stat("Trades", ts.length)}
        ${stat("Win rate", Math.round(wins / ts.length * 100) + "%")}
        ${stat("Active days", activeDays)}
        ${stat("Best month", best ? MON[best.i] : "—", "up")}
        ${stat("Worst month", worst ? MON[worst.i] : "—", "down")}
      </div>
      <div class="panel"><h4 style="margin-bottom:4px">Monthly P&amp;L</h4><p class="psub">Realized, by month</p>
        ${bars}</div>
      <div class="panel" style="margin-top:20px;padding:0;overflow:hidden">
        <table><thead><tr><th>Month</th><th>P&amp;L</th><th>Trades</th><th>Win rate</th><th>Days</th></tr></thead><tbody>${rows}</tbody></table>
      </div>`;
  }

  // ---------- boot ----------
  setInterval(() => fetch("/api/heartbeat", { method: "POST" }).catch(() => {}), 10000);
  fetch("/api/heartbeat", { method: "POST" }).catch(() => {});
  api("/api/status").then(s => {
    if (s.has_key) { $("#gateKeyState").textContent = "A key is already stored."; }
    if (Array.isArray(s.presets)) {
      presetList = s.presets;
      const sel = $("#gatePreset");
      if (sel) { sel.innerHTML = presetOptions("elite_10k"); $("#gateCustom").style.display = "none"; }
    }
  }).catch(() => {});

  /* ---------------------------------------------------------------- Bots / EA */
  let botsInit = false, botPollTimer = null, botOpenId = null;
  const escH = s => String(s == null ? "" : s).replace(/[&<>"]/g,
    c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const bMoney = n => (n >= 0 ? "+$" : "-$") + Math.abs(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const sgn = n => (n > 0 ? "pos" : n < 0 ? "neg" : "");

  async function loadBots() {
    if (!botsInit) {
      botsInit = true;
      // market list from status
      try {
        const s = await api("/api/status");
        const mk = (s.markets || ["NQ", "ES", "NAS100", "BTC", "ETH"]);
        $("#botMarket").innerHTML = mk.map(m => `<option>${escH(m)}</option>`).join("");
      } catch (e) { $("#botMarket").innerHTML = "<option>NQ</option>"; }
      $("#botTemplate").onclick = async () => {
        const t = await api("/api/bot/template"); $("#botCode").value = t.code;
      };
      $("#botBacktest").onclick = runBacktest;
      $("#botDeploy").onclick = deployBot;
      if (!$("#botCode").value.trim()) $("#botTemplate").onclick();
    }
    refreshBotList();
    if (!botPollTimer) botPollTimer = setInterval(refreshBotList, 4000);
  }

  function botPayload(extra) {
    return Object.assign({
      code: $("#botCode").value,
      market: $("#botMarket").value,
      size: parseFloat($("#botSize").value) || 1,
      preset: $("#botPreset").value,
    }, extra || {});
  }

  async function runBacktest() {
    const btn = $("#botBacktest"); btn.disabled = true; btn.textContent = "Running…";
    $("#botResult").innerHTML = '<div class="br-empty">Running backtest…</div>';
    try {
      const r = await api("/api/bot/backtest", "POST", botPayload());
      renderBacktest(r);
    } catch (e) {
      $("#botResult").innerHTML = `<div class="br-err">${escH(e.message)}</div>`;
    } finally { btn.disabled = false; btn.textContent = "Backtest"; }
  }

  async function deployBot() {
    const name = prompt("Name this bot:", "EMA cross");
    if (name === null) return;
    const btn = $("#botDeploy"); btn.disabled = true;
    try {
      await api("/api/bot/deploy", "POST", botPayload({ name }));
      refreshBotList();
    } catch (e) {
      $("#botResult").innerHTML = `<div class="br-err">${escH(e.message)}</div>`;
    } finally { btn.disabled = false; }
  }

  function equitySvg(curve, start) {
    if (!curve || curve.length < 2) return "";
    const w = 100, h = 40, lo = Math.min(start, ...curve), hi = Math.max(start, ...curve);
    const rng = (hi - lo) || 1;
    const x = i => (i / (curve.length - 1)) * w;
    const y = v => h - ((v - lo) / rng) * h;
    const pts = curve.map((v, i) => `${x(i).toFixed(2)},${y(v).toFixed(2)}`).join(" ");
    const base = y(start).toFixed(2);
    const up = curve[curve.length - 1] >= start;
    const col = up ? "var(--up)" : "var(--down)";
    return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
      <line x1="0" y1="${base}" x2="${w}" y2="${base}" stroke="var(--rule2)" stroke-width="0.5" stroke-dasharray="2 2"/>
      <polyline points="${pts}" fill="none" stroke="${col}" stroke-width="1" vector-effect="non-scaling-stroke"/></svg>`;
  }

  function renderBacktest(r) {
    const m = r.metrics;
    if (r.error) { $("#botResult").innerHTML = `<div class="br-err">${escH(r.error)}</div>`; return; }
    const kpi = (k, v, cls) => `<div class="br-kpi"><div class="k">${k}</div><div class="v ${cls || ""}">${v}</div></div>`;
    const pf = m.profit_factor == null ? "∞" : m.profit_factor;
    const px = v => Number(v).toLocaleString(undefined, { maximumFractionDigits: 2 });
    const rows = r.trades.slice(-60).reverse().map(t => `<tr>
      <td>${t.side === "long" ? "Long" : "Short"}</td>
      <td>${px(t.entry)}</td><td>${px(t.exit)}</td>
      <td class="${sgn(t.pnl)}">${bMoney(t.pnl)}</td>
      <td>${t.r == null ? "—" : t.r.toFixed(2) + "R"}</td>
      <td>${escH(t.reason)}</td></tr>`).join("");
    const src = r.source === "live-history" ? "live MFP history" : "sample data";
    $("#botResult").innerHTML = `
      <div class="br-head"><h4>Backtest</h4><span class="tag">${escH(r.market)} · ${r.bars} bars · ${src}</span></div>
      <div class="br-kpis">
        ${kpi("Net P&L", bMoney(m.net_pnl), sgn(m.net_pnl))}
        ${kpi("Return", m.return_pct + "%", sgn(m.net_pnl))}
        ${kpi("Trades", m.trades)}
        ${kpi("Win rate", m.win_rate + "%")}
        ${kpi("Profit factor", pf)}
        ${kpi("Avg R", m.avg_r == null ? "—" : m.avg_r)}
        ${kpi("Max DD", bMoney(-m.max_drawdown), "neg")}
        ${kpi("Target", m.passed_target ? "Passed" : (m.breached ? "Breached" : "—"), m.passed_target ? "pos" : (m.breached ? "neg" : ""))}
      </div>
      ${r.equity_curve && r.equity_curve.length > 1 ? `<div class="br-eq"><div class="lab">Equity</div>${equitySvg(r.equity_curve, m.final_equity - m.net_pnl)}</div>` : ""}
      ${rows ? `<div class="br-trades"><table><thead><tr><th>Side</th><th>Entry</th><th>Exit</th><th>P&L</th><th>R</th><th>Why</th></tr></thead><tbody>${rows}</tbody></table></div>` : '<div class="br-empty">No trades taken on this data.</div>'}
      ${r.log && r.log.length ? `<div class="br-log">${r.log.slice(-12).map(escH).join("\n")}</div>` : ""}`;
  }

  async function refreshBotList() {
    if (!$("#view-bots").classList.contains("on")) {
      if (botPollTimer) { clearInterval(botPollTimer); botPollTimer = null; }
      return;
    }
    let bots = [];
    try { bots = (await api("/api/bots")).bots || []; } catch (e) { return; }
    const el = $("#botList");
    if (!bots.length) { el.innerHTML = '<div class="bot-empty">No bots deployed yet. Write a strategy above and hit <b>Deploy live</b> during a live session.</div>'; return; }
    el.innerHTML = bots.map(b => {
      const st = b.breached ? '<span class="bc-st brch">breached</span>'
        : b.status === "running" ? '<span class="bc-st run">running</span>'
        : '<span class="bc-st">stopped</span>';
      return `<div class="bot-card" data-id="${b.id}">
        <div class="bc-top"><span class="bc-name">${escH(b.name)}</span>${st}</div>
        <div class="bc-grid">
          <span class="k">Net</span><span class="v ${sgn(b.net_pnl)}">${bMoney(b.net_pnl)}</span>
          <span class="k">Return</span><span class="v ${sgn(b.net_pnl)}">${b.return_pct}%</span>
          <span class="k">Trades</span><span class="v">${b.trades}</span>
          <span class="k">Win rate</span><span class="v">${b.win_rate}%</span>
        </div>
        <div class="bc-actions">
          ${b.status === "running" ? `<button class="btn sm" data-stop="${b.id}">Stop</button>` : `<button class="btn sm" data-del="${b.id}">Remove</button>`}
        </div></div>`;
    }).join("");
    el.querySelectorAll("[data-stop]").forEach(btn => btn.onclick = async () => {
      await api("/api/bot/stop", "POST", { id: btn.dataset.stop }); refreshBotList();
    });
    el.querySelectorAll("[data-del]").forEach(btn => btn.onclick = async () => {
      await api("/api/bot?id=" + encodeURIComponent(btn.dataset.del), "DELETE"); refreshBotList();
    });
  }
})();

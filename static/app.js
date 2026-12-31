/* Darshan Straddle Dashboard Client */
(() => {
  const state = {
    snapshot: null,
    activeTab: localStorage.getItem("ds_active_tab") || "live",
    chains: { NIFTY: null, SENSEX: null },
    expiryChoice: { NIFTY: "", SENSEX: "" },
    strikesRange: { NIFTY: 10, SENSEX: 10 },
    payoffCtrl: {
      NIFTY: { targetDte: null, ivShift: 0, data: null },
      SENSEX: { targetDte: null, ivShift: 0, data: null },
    },
    basketResult: { NIFTY: null, SENSEX: null },
    brokerBook: null,
    backtest: null,
    backtestBusy: false,
    pollTimer: null,
    syncingSettings: false,
    envLoaded: false,
    snapshotBusy: false,
  };

  // ---------- Helpers ----------
  const $ = (id) => document.getElementById(id);

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtNum(v, dec = 2) {
    const n = Number(v || 0);
    return n.toLocaleString("en-IN", { minimumFractionDigits: dec, maximumFractionDigits: dec });
  }

  function fmtInr(v, signed = false) {
    const n = Number(v || 0);
    const abs = Math.abs(n).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    if (n < 0) return `-₹${abs}`;
    return `${signed && n > 0 ? "+" : ""}₹${abs}`;
  }

  function fmtOi(v) {
    const n = Number(v || 0);
    if (!Number.isFinite(n) || n === 0) return "0";
    if (Math.abs(n) >= 1e7) return `${(n / 1e7).toFixed(2)}Cr`;
    if (Math.abs(n) >= 1e5) return `${(n / 1e5).toFixed(2)}L`;
    return Math.round(n).toLocaleString("en-IN");
  }

  function fmtSignedOi(v) {
    const n = Number(v || 0);
    if (!n) return "";
    const s = fmtOi(Math.abs(n));
    return n > 0 ? `+${s}` : `-${s}`;
  }

  function toast(msg, kind = "info") {
    const host = $("toastHost");
    if (!host) return;
    const el = document.createElement("div");
    el.className = `toast ${kind === "err" ? "toast-err" : kind === "ok" ? "toast-ok" : ""}`;
    el.textContent = msg;
    host.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function api(url, opts = {}) {
    const timeoutMs = Number(opts.timeoutMs || 25000);
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), timeoutMs);
    let res;
    try {
      res = await fetch(url, {
        headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
        signal: ctrl.signal,
        ...opts,
      });
    } catch (err) {
      if (err && err.name === "AbortError") {
        throw new Error(`Request timed out (${Math.round(timeoutMs / 1000)}s): ${url}`);
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }
    const text = await res.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { ok: false, error: text || res.statusText };
    }
    if (!res.ok) {
      throw new Error(data.error || data.detail || `HTTP ${res.status}`);
    }
    return data;
  }

  function applyTheme(choice) {
    const val = choice || localStorage.getItem("ds_theme") || "Light";
    localStorage.setItem("ds_theme", val);
    let resolved = val.toLowerCase();
    if (resolved === "auto") {
      resolved = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    }
    document.documentElement.setAttribute("data-theme", resolved);
    if ($("uiThemeSelect") && $("uiThemeSelect").value !== val) {
      $("uiThemeSelect").value = val;
    }
  }

  function computeMarketableLimit(refLtp, side, bufPct, minPts) {
    const base = Math.max(0.05, Number(refLtp || 0));
    const roundTick = (x) => Math.round(Math.round(x / 0.05) * 0.05 * 100) / 100;
    if (String(side).toUpperCase() === "B") {
      return roundTick(base * (1 + Math.max(0, bufPct) / 100) + Math.max(0, minPts));
    }
    const floorPx = base > 0.5 ? 0.5 : 0.05;
    const bufPx = base * (1 - Math.max(0, bufPct) / 100) - Math.max(0, minPts);
    return roundTick(Math.max(bufPx, floorPx));
  }

  function fmtInrCompact(v, signed = false) {
    const n = Number(v || 0);
    const hasDec = Math.abs(n % 1) >= 0.005;
    const abs = Math.abs(n).toLocaleString("en-IN", {
      minimumFractionDigits: hasDec ? 2 : 0,
      maximumFractionDigits: 2,
    });
    if (n < 0) return `-₹${abs}`;
    return `${signed && n > 0 ? "+" : ""}₹${abs}`;
  }

  // ---------- SVG Charts ----------
  function renderMtmSvgChart(hostEl, points, titleText = "") {
    if (!hostEl) return;
    if (!points || points.length === 0) {
      hostEl.innerHTML = `<div style="padding:28px; text-align:center; color:var(--text-muted);">No intraday MTM snapshots recorded yet.</div>`;
      return;
    }
    const W = 920;
    const H = 260;
    const pad = { l: 64, r: 24, t: 28, b: 36 };
    const vals = points.map((p) => Number(p.total_mtm ?? p.mtm ?? 0));

    let favIdx = 0;
    let advIdx = 0;
    for (let i = 1; i < vals.length; i++) {
      if (vals[i] > vals[favIdx]) favIdx = i;
      if (vals[i] < vals[advIdx]) advIdx = i;
    }
    const favVal = vals[favIdx];
    const advVal = vals[advIdx];
    const favTime = points[favIdx]?.time || "—";
    const advTime = points[advIdx]?.time || "—";

    let minV = Math.min(0, ...vals);
    let maxV = Math.max(0, ...vals);
    if (maxV - minV < 100) {
      maxV += 100;
      minV -= 100;
    }
    const span = maxV - minV || 1;
    const xOf = (i) =>
      points.length === 1
        ? pad.l + (W - pad.l - pad.r) / 2
        : pad.l + (i / (points.length - 1)) * (W - pad.l - pad.r);
    const yOf = (v) => pad.t + ((maxV - v) / span) * (H - pad.t - pad.b);
    const yZero = yOf(0);

    const coords = points.map((p, i) => [xOf(i), yOf(vals[i]), p]);
    const lineD = coords.map((c, i) => `${i === 0 ? "M" : "L"}${c[0].toFixed(1)},${c[1].toFixed(1)}`).join(" ");
    const areaD =
      `${lineD} L${coords[coords.length - 1][0].toFixed(1)},${yZero.toFixed(1)} ` +
      `L${coords[0][0].toFixed(1)},${yZero.toFixed(1)} Z`;

    const lastPt = coords[coords.length - 1];
    const lastVal = vals[vals.length - 1];
    const strokeCol = lastVal >= 0 ? "#10b981" : "#ef4444";
    const fillCol = lastVal >= 0 ? "rgba(16,185,129,0.16)" : "rgba(239,68,68,0.16)";

    // Y ticks
    const yTicks = [0, 0.25, 0.5, 0.75, 1].map((t) => minV + t * span);
    const xIndices = points.length <= 6
      ? points.map((_, i) => i)
      : [0, 1, 2, 3, 4, 5, 6, 7].map((k) => Math.round((k / 7) * (points.length - 1)));

    const gridSvg = yTicks
      .map((yv) => {
        const y = yOf(yv).toFixed(1);
        return `<line x1="${pad.l}" y1="${y}" x2="${W - pad.r}" y2="${y}" stroke="var(--border)" stroke-dasharray="3,3" />
                <text x="${pad.l - 8}" y="${Number(y) + 4}" text-anchor="end" fill="var(--text-muted)" font-size="10.5">${esc(fmtInrCompact(yv, false))}</text>`;
      })
      .join("");

    const xTicksSvg = [...new Set(xIndices)]
      .map((idx) => {
        const x = xOf(idx).toFixed(1);
        const lbl = points[idx].time || "";
        return `<text x="${x}" y="${H - 12}" text-anchor="middle" fill="var(--text-muted)" font-size="10.5">${esc(lbl)}</text>`;
      })
      .join("");

    const favCls = favVal >= 0 ? "pos" : "neg";
    const advCls = advVal < 0 ? "neg" : "pos";
    const lastLblX = Math.min(W - pad.r - 4, Math.max(pad.l + 30, lastPt[0]));
    const lastLblY = Math.max(pad.t + 10, lastPt[1] - 10);

    hostEl.innerHTML = `
      <div style="display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px; margin-bottom:8px; font-size:12.5px;">
        <span style="color:var(--text-muted);">Session P&amp;L (₹) – 1-minute marks · hover for time / value</span>
        <span style="font-variant-numeric:tabular-nums;">
          favourable <strong class="${favCls}">${esc(fmtInrCompact(favVal, false))} @ ${esc(favTime)}</strong>
          <span style="color:var(--text-muted); margin:0 4px;">·</span>
          adverse <strong class="${advCls}">${esc(fmtInrCompact(advVal, false))} @ ${esc(advTime)}</strong>
        </span>
      </div>
      <div class="chart-host">
        <svg viewBox="0 0 ${W} ${H}" style="width:100%; height:auto; display:block;">
          ${gridSvg}
          <line x1="${pad.l}" y1="${yZero.toFixed(1)}" x2="${W - pad.r}" y2="${yZero.toFixed(1)}" stroke="var(--border-strong)" stroke-width="1.2" stroke-dasharray="4,3" />
          <path d="${areaD}" fill="${fillCol}" />
          <path d="${lineD}" fill="none" stroke="${strokeCol}" stroke-width="2.2" />
          <circle cx="${lastPt[0].toFixed(1)}" cy="${lastPt[1].toFixed(1)}" r="4" fill="${strokeCol}" />
          <text x="${lastLblX.toFixed(1)}" y="${lastLblY.toFixed(1)}" text-anchor="end" fill="${strokeCol}" font-size="11" font-weight="700">${esc(fmtInrCompact(lastVal, false))}</text>
          ${xTicksSvg}
          <line class="hover-line" x1="0" y1="${pad.t}" x2="0" y2="${H - pad.b}" stroke="var(--primary)" stroke-dasharray="3,3" style="display:none;" />
          <circle class="hover-dot" cx="0" cy="0" r="4.5" fill="${strokeCol}" stroke="#fff" stroke-width="1.5" style="display:none;" />
        </svg>
        <div class="chart-tooltip"></div>
      </div>
    `;

    const wrap = hostEl.querySelector(".chart-host");
    const svg = wrap.querySelector("svg");
    const hLine = wrap.querySelector(".hover-line");
    const hDot = wrap.querySelector(".hover-dot");
    const tip = wrap.querySelector(".chart-tooltip");

    svg.addEventListener("mousemove", (ev) => {
      const rect = svg.getBoundingClientRect();
      const mx = ((ev.clientX - rect.left) / rect.width) * W;
      let best = 0;
      let bestD = Infinity;
      for (let i = 0; i < coords.length; i++) {
        const d = Math.abs(coords[i][0] - mx);
        if (d < bestD) {
          bestD = d;
          best = i;
        }
      }
      const [cx, cy, pt] = coords[best];
      hLine.setAttribute("x1", cx.toFixed(1));
      hLine.setAttribute("x2", cx.toFixed(1));
      hLine.style.display = "block";
      hDot.setAttribute("cx", cx.toFixed(1));
      hDot.setAttribute("cy", cy.toFixed(1));
      hDot.style.display = "block";

      const pxLeft = Math.min(rect.width - 170, Math.max(8, (cx / W) * rect.width + 10));
      const pxTop = Math.max(8, (cy / H) * rect.height - 40);
      tip.style.left = `${pxLeft}px`;
      tip.style.top = `${pxTop}px`;
      tip.style.display = "block";
      tip.innerHTML = `<strong>${esc(pt.time || "")}</strong>${titleText ? ` (${esc(titleText)})` : ""}<br/>
        Total MTM: <b>${esc(fmtInr(pt.mtm ?? pt.total_mtm ?? 0, true))}</b>`;
    });
    svg.addEventListener("mouseleave", () => {
      hLine.style.display = "none";
      hDot.style.display = "none";
      tip.style.display = "none";
    });
  }

  function renderPayoffSvg(hostEl, payoff, spot) {
    if (!hostEl) return;
    const curve = (payoff && payoff.curve) || [];
    if (!curve.length) {
      hostEl.innerHTML = `<div style="padding:36px; text-align:center; color:var(--text-muted);">Add options to the basket (or hover any strike and click B / S) to see live Payoff Chart.</div>`;
      return;
    }
    const W = 720;
    const H = 290;
    const pad = { l: 64, r: 22, t: 22, b: 34 };
    const spots = curve.map((c) => Number(c.spot));
    const expVals = curve.map((c) => Number(c.expiry_pnl));
    const tgtVals = curve.map((c) => Number(c.target_pnl));

    const minS = Math.min(...spots);
    const maxS = Math.max(...spots);
    let minY = Math.min(0, ...expVals, ...tgtVals);
    let maxY = Math.max(0, ...expVals, ...tgtVals);
    if (maxY - minY < 100) {
      maxY += 100;
      minY -= 100;
    }
    const yPad = (maxY - minY) * 0.08;
    minY -= yPad;
    maxY += yPad;

    const xOf = (s) => pad.l + ((s - minS) / (maxS - minS || 1)) * (W - pad.l - pad.r);
    const yOf = (y) => pad.t + ((maxY - y) / (maxY - minY || 1)) * (H - pad.t - pad.b);
    const y0 = yOf(0);

    const expPts = curve.map((c) => [xOf(c.spot), yOf(c.expiry_pnl), c]);
    const expLineD = expPts.map((p, i) => `${i === 0 ? "M" : "L"}${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" ");
    const tgtLineD = curve
      .map((c, i) => `${i === 0 ? "M" : "L"}${xOf(c.spot).toFixed(1)},${yOf(c.target_pnl).toFixed(1)}`)
      .join(" ");
    const areaD = `${expLineD} L${expPts[expPts.length - 1][0].toFixed(1)},${y0.toFixed(1)} L${expPts[0][0].toFixed(1)},${y0.toFixed(1)} Z`;

    const clipId = `clip_${Math.random().toString(36).slice(2, 8)}`;
    const yTicks = [0, 0.25, 0.5, 0.75, 1].map((t) => minY + t * (maxY - minY));
    const xTicks = [0, 0.2, 0.4, 0.6, 0.8, 1].map((t) => Math.round(minS + t * (maxS - minS)));
    const spotX = spot && spot >= minS && spot <= maxS ? xOf(spot) : null;

    hostEl.innerHTML = `
      <div class="chart-host">
        <svg viewBox="0 0 ${W} ${H}" style="width:100%; height:auto; display:block;">
          <defs>
            <clipPath id="${clipId}_pos">
              <rect x="${pad.l}" y="${pad.t}" width="${W - pad.l - pad.r}" height="${Math.max(0, y0 - pad.t)}" />
            </clipPath>
            <clipPath id="${clipId}_neg">
              <rect x="${pad.l}" y="${y0}" width="${W - pad.l - pad.r}" height="${Math.max(0, H - pad.b - y0)}" />
            </clipPath>
          </defs>
          ${yTicks
            .map((yv) => {
              const yy = yOf(yv).toFixed(1);
              return `<line x1="${pad.l}" y1="${yy}" x2="${W - pad.r}" y2="${yy}" stroke="var(--border)" stroke-dasharray="3,3" />
                      <text x="${pad.l - 8}" y="${Number(yy) + 4}" text-anchor="end" fill="var(--text-muted)" font-size="10.5">${esc(fmtInr(yv, false).replace(".00", ""))}</text>`;
            })
            .join("")}
          ${xTicks
            .map((sv) => {
              const xx = xOf(sv).toFixed(1);
              return `<text x="${xx}" y="${H - 10}" text-anchor="middle" fill="var(--text-muted)" font-size="10.5">${sv.toLocaleString("en-IN")}</text>`;
            })
            .join("")}
          <path d="${areaD}" fill="rgba(16,185,129,0.22)" clip-path="url(#${clipId}_pos)" />
          <path d="${areaD}" fill="rgba(239,68,68,0.20)" clip-path="url(#${clipId}_neg)" />
          <line x1="${pad.l}" y1="${y0.toFixed(1)}" x2="${W - pad.r}" y2="${y0.toFixed(1)}" stroke="var(--border-strong)" stroke-width="1.2" />
          ${
            spotX !== null
              ? `<line x1="${spotX.toFixed(1)}" y1="${pad.t}" x2="${spotX.toFixed(1)}" y2="${H - pad.b}" stroke="var(--text-muted)" stroke-dasharray="4,4" />
                 <text x="${spotX.toFixed(1)}" y="${pad.t + 11}" text-anchor="middle" fill="var(--primary)" font-size="10.5" font-weight="700">Spot ${fmtNum(spot, 1)}</text>`
              : ""
          }
          <path d="${tgtLineD}" fill="none" stroke="#2563eb" stroke-width="2" stroke-dasharray="5,4" />
          <path d="${expLineD}" fill="none" stroke="#0f172a" stroke-width="2.1" class="payoff-exp-stroke" />
          <line class="hover-line" x1="0" y1="${pad.t}" x2="0" y2="${H - pad.b}" stroke="var(--primary)" stroke-dasharray="3,3" style="display:none;" />
        </svg>
        <div class="chart-tooltip"></div>
      </div>
    `;

    // Adapt dark mode expiry stroke color
    if (document.documentElement.getAttribute("data-theme") === "dark") {
      const pEl = hostEl.querySelector(".payoff-exp-stroke");
      if (pEl) pEl.setAttribute("stroke", "#e2e8f0");
    }

    const wrap = hostEl.querySelector(".chart-host");
    const svg = wrap.querySelector("svg");
    const hLine = wrap.querySelector(".hover-line");
    const tip = wrap.querySelector(".chart-tooltip");
    svg.addEventListener("mousemove", (ev) => {
      const rect = svg.getBoundingClientRect();
      const mx = ((ev.clientX - rect.left) / rect.width) * W;
      let best = 0;
      let bestD = Infinity;
      for (let i = 0; i < expPts.length; i++) {
        const d = Math.abs(expPts[i][0] - mx);
        if (d < bestD) {
          bestD = d;
          best = i;
        }
      }
      const [cx, cy, c] = expPts[best];
      hLine.setAttribute("x1", cx.toFixed(1));
      hLine.setAttribute("x2", cx.toFixed(1));
      hLine.style.display = "block";
      const pxLeft = Math.min(rect.width - 175, Math.max(8, (cx / W) * rect.width + 10));
      const pxTop = Math.max(8, (cy / H) * rect.height - 32);
      tip.style.left = `${pxLeft}px`;
      tip.style.top = `${pxTop}px`;
      tip.style.display = "block";
      tip.innerHTML = `Spot: <b>${fmtNum(c.spot, 0)}</b><br/>
        Expiry P/L: <b>${esc(fmtInr(c.expiry_pnl, true))}</b><br/>
        Target P/L: <b style="color:#60a5fa">${esc(fmtInr(c.target_pnl, true))}</b>`;
    });
    svg.addEventListener("mouseleave", () => {
      hLine.style.display = "none";
      tip.style.display = "none";
    });
  }

  // ---------- Separated Legs & Window Tables (with Thick Group Borders) ----------
  function renderIndexLegsTable(legs, indexName, emptyNote = "") {
    const filtered = (legs || []).filter((l) => String(l.index_name || "NIFTY").toUpperCase() === indexName);
    if (!filtered.length) {
      return `<div class="banner banner-info">${esc(emptyNote || `No ${indexName} trades yet.`)}</div>`;
    }

    const sorted = [...filtered].sort((a, b) => {
      const aw = Number(a.window_index ?? 999);
      const bw = Number(b.window_index ?? 999);
      if (aw !== bw) return aw - bw;
      return String(a.option_type || "").localeCompare(String(b.option_type || ""));
    });

    const groups = new Map();
    for (const l of sorted) {
      const k = `${l.index_name || indexName}_${l.role || "STRADDLE"}_${l.window_index ?? 0}`;
      if (!groups.has(k)) groups.set(k, []);
      groups.get(k).push(l);
    }

    let ceTotal = 0;
    let peTotal = 0;
    let totalPnl = 0;
    const rowsHtml = [];

    for (const [, grp] of groups.entries()) {
      grp.forEach((leg, i) => {
        const pnl = Number(leg.mtm || 0);
        totalPnl += pnl;
        if (leg.option_type === "CE") ceTotal += pnl;
        else if (leg.option_type === "PE") peTotal += pnl;

        const cls = ["win-group"];
        if (i === 0) cls.push("win-start");
        if (i === grp.length - 1) cls.push("win-end");
        if (leg.role === "HEDGE") cls.push("win-hedge");

        const optPill =
          leg.option_type === "CE"
            ? `<span class="pill-ce">CALL (CE)</span>`
            : `<span class="pill-pe">PUT (PE)</span>`;
        const winLbl = leg.role === "HEDGE" ? "Hedge" : `W#${leg.window_index ?? 0}`;
        const pnlCls = pnl > 0 ? "pos" : pnl < 0 ? "neg" : "";

        rowsHtml.push(`
          <tr class="${cls.join(" ")}">
            <td><strong>${esc(leg.index_name || indexName)}</strong></td>
            <td>${esc(leg.role || "")}</td>
            <td>${esc(winLbl)}</td>
            <td><code>${esc(leg.trading_symbol || "")}</code></td>
            <td>${optPill}</td>
            <td>${esc(leg.expiry || "")}</td>
            <td>${esc(leg.side || "")}</td>
            <td>${esc(leg.quantity || 0)}</td>
            <td>${esc(leg.entry_time || "—")}</td>
            <td>${fmtNum(leg.entry_price)}</td>
            <td>${esc(leg.exit_time || "—")}</td>
            <td>${Number(leg.exit_price || 0) > 0 ? fmtNum(leg.exit_price) : "—"}</td>
            <td>${fmtNum(leg.current_ltp)}</td>
            <td>${Number(leg.sl_trigger || 0) > 0 ? fmtNum(leg.sl_trigger) : "—"}</td>
            <td><code>${esc(leg.sl_order_id || "—")}</code></td>
            <td><span class="badge ${leg.status === "OPEN" ? "badge-run" : "badge-muted"}">${esc(leg.status || "")}</span></td>
            <td class="${pnlCls}"><strong>${esc(fmtInr(pnl, true))}</strong></td>
            <td>${esc(leg.exit_reason || "—")}</td>
          </tr>
        `);
      });
    }

    const ceCls = ceTotal >= 0 ? "pos" : "neg";
    const peCls = peTotal >= 0 ? "pos" : "neg";
    const totCls = totalPnl >= 0 ? "pos" : "neg";

    return `
      <div class="table-scroll">
        <table class="data-table legs-table">
          <thead>
            <tr>
              <th>Index</th><th>Kind</th><th>Win</th><th>Symbol</th><th>CE/PE</th><th>Expiry</th>
              <th>Side</th><th>Qty</th><th>Entry Time</th><th>Entry ₹</th><th>Exit Time</th><th>Exit ₹</th>
              <th>LTP ₹</th><th>SL Trig ₹</th><th>SL Order ID</th><th>Status</th><th>P/L ₹</th><th>Reason</th>
            </tr>
          </thead>
          <tbody>${rowsHtml.join("")}</tbody>
          <tfoot>
            <tr>
              <td colspan="4">${esc(indexName)} Total</td>
              <td colspan="4" class="${ceCls}">CALL (CE): ${esc(fmtInr(ceTotal, true))}</td>
              <td colspan="4" class="${peCls}">PUT (PE): ${esc(fmtInr(peTotal, true))}</td>
              <td colspan="6" class="${totCls}" style="text-align:right;">Total ${esc(indexName)} P/L: ${esc(fmtInr(totalPnl, true))}</td>
            </tr>
          </tfoot>
        </table>
      </div>
    `;
  }

  function renderIndexWindowTable(winRows, indexName) {
    const rows = (winRows || []).filter((r) => String(r.index_name || "").toUpperCase() === indexName);
    if (!rows.length) {
      return `<div class="kpi-sub">No ${indexName} window data.</div>`;
    }
    let ceSum = 0;
    let peSum = 0;
    let totSum = 0;
    const body = rows
      .map((r) => {
        ceSum += Number(r.ce_pnl || 0);
        peSum += Number(r.pe_pnl || 0);
        totSum += Number(r.total_pnl || 0);
        const ceCls = r.ce_pnl > 0 ? "pos" : r.ce_pnl < 0 ? "neg" : "";
        const peCls = r.pe_pnl > 0 ? "pos" : r.pe_pnl < 0 ? "neg" : "";
        const tCls = r.total_pnl > 0 ? "pos" : r.total_pnl < 0 ? "neg" : "";
        return `
          <tr>
            <td><strong>${esc(r.label)}</strong></td>
            <td>${esc(r.time_slot)}</td>
            <td class="${ceCls}">${r.has_trades ? esc(fmtInr(r.ce_pnl, true)) : "—"}</td>
            <td class="${peCls}">${r.has_trades ? esc(fmtInr(r.pe_pnl, true)) : "—"}</td>
            <td class="${tCls}"><strong>${r.has_trades ? esc(fmtInr(r.total_pnl, true)) : "—"}</strong></td>
            <td><span class="badge badge-muted">${esc(r.status)}</span></td>
          </tr>
        `;
      })
      .join("");
    return `
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>Straddle Window</th><th>Time Slot</th><th>CALL (CE) P/L</th>
              <th>PUT (PE) P/L</th><th>Window Total P/L</th><th>Status</th>
            </tr>
          </thead>
          <tbody>${body}</tbody>
          <tfoot>
            <tr>
              <td colspan="2">${esc(indexName)} Windows Total</td>
              <td class="${ceSum >= 0 ? "pos" : "neg"}">${esc(fmtInr(ceSum, true))}</td>
              <td class="${peSum >= 0 ? "pos" : "neg"}">${esc(fmtInr(peSum, true))}</td>
              <td class="${totSum >= 0 ? "pos" : "neg"}">${esc(fmtInr(totSum, true))}</td>
              <td></td>
            </tr>
          </tfoot>
        </table>
      </div>
    `;
  }

  function applyEnvInfo(env, forceOverwrite = false) {
    if (!env) return;
    $("envHintText").textContent =
      env.has_consumer_key && env.has_mpin
        ? `.env credentials loaded (${env.ucc || "UCC"} • ${env.environment || "prod"}).`
        : env.has_consumer_key
        ? `.env partially loaded (${env.ucc || "UCC"} • set MPIN in .env or below).`
        : `Enter Kotak Neo credentials below (or configure .env).`;
    if (forceOverwrite || !state.envLoaded) {
      if (forceOverwrite || env.consumer_key) $("loginConsumerKey").value = env.consumer_key || "";
      if (forceOverwrite || env.mobile_number) $("loginMobile").value = env.mobile_number || "";
      if (forceOverwrite || env.ucc) $("loginUcc").value = env.ucc || "";
      if (forceOverwrite || env.mpin) $("loginMpin").value = env.mpin || "";
      if (forceOverwrite || env.totp_secret) $("loginTotpSecret").value = env.totp_secret || "";
      if (env.environment) $("loginEnv").value = env.environment;
      state.envLoaded = true;
    }
  }

  async function loadEnvCredentials(forceOverwrite = false) {
    const res = await api("/api/env-credentials");
    applyEnvInfo(res.env_info || {}, forceOverwrite);
    return res.env_info || {};
  }

  // ---------- Render Sidebar & Header ----------
  function syncHeaderAndSidebar(snap) {
    if (!snap) return;
    const isLive = snap.trade_mode === "LIVE";
    $("hdrModeBadge").className = `badge ${isLive ? "badge-live" : "badge-paper"}`;
    $("hdrModeBadge").textContent = isLive ? "🔴 LIVE" : "🧪 PAPER";

    $("hdrRunBadge").className = `badge ${snap.running ? "badge-run" : "badge-stop"}`;
    $("hdrRunBadge").textContent = snap.running ? "🟢 RUNNING" : "🟡 STOPPED";

    const stratDisp = (Array.isArray(snap.active_indices) && snap.active_indices.length)
      ? snap.active_indices.join(" + ")
      : (snap.active_index || snap.strategy_indices || "NIFTY");
    $("hdrMeta").textContent =
      `IST: ${snap.now_ist} (${snap.weekday}) • Active Strategy: ${stratDisp} • Feed: ${snap.feed_source} • Last Tick: ${snap.last_tick_at || "Never"}`;

    $("btnStartMain").style.display = snap.running ? "none" : "inline-flex";
    $("btnStopMain").style.display = snap.running ? "inline-flex" : "none";
    $("btnStartSide").disabled = !!snap.running;
    $("btnStopSide").disabled = !snap.running;
    const btnClr = $("btnClearCache");
    if (btnClr) {
      const cs = snap.cache_stats || { files: 0, size_mb: 0 };
      const szTxt = Number(cs.size_mb || 0).toFixed(1);
      btnClr.disabled = !!snap.running;
      btnClr.textContent = `🗑️ Clear Past Cache (${szTxt} MB)`;
      btnClr.title = snap.running
        ? "Stop Engine before clearing cache"
        : `Delete ${cs.files || 0} past CSV file(s) (${szTxt} MB) and keep today's files`;
    }

    // Alert banner
    const banners = [];
    if (!snap.running) {
      banners.push(`<div class="banner banner-warn">⚠️ <span><strong>Strategy Engine is STOPPED</strong> — live prices update cleanly, but scheduled entries, exits, and SLs will NOT execute until you click <strong>▶ Start Engine</strong>.</span></div>`);
    }
    if (snap.last_error) {
      banners.push(`<div class="banner banner-err"><span><strong>Engine Notice:</strong> ${esc(snap.last_error)}</span></div>`);
    }
    $("engineAlertBanner").innerHTML = banners.join("");

    // Kotak Auth box
    const badge = $("kotakStatusBadge");
    if (snap.kotak_logged_in) {
      badge.className = "badge badge-run";
      badge.textContent = "Connected";
      $("kotakConnectedBox").style.display = "flex";
      $("kotakConnectedText").textContent = `UCC: ${snap.kotak_ucc || "—"} | Login: ${snap.last_login_time || "—"}`;
    } else {
      badge.className = "badge badge-muted";
      badge.textContent = "Offline";
      $("kotakConnectedBox").style.display = "none";
    }
    applyEnvInfo(snap.env_info, false);

    // Sync settings inputs (skip active focused field!)
    const s = snap.settings || {};
    const setVal = (id, val) => {
      const el = $(id);
      if (!el || document.activeElement === el) return;
      if (el.type === "checkbox") el.checked = Boolean(val);
      else if (String(el.value) !== String(val ?? "")) el.value = val ?? "";
    };
    setVal("setTradeMode", s.trade_mode || "PAPER");
    setVal("setStrategyIndex", s.strategy_indices || "AUTO");
    setVal("setProductType", s.product_type || "MIS");
    setVal("setExitOrderType", s.exit_order_type || "L");
    setVal("setBuyLimitBufPct", s.entry_limit_buffer_pct ?? 2.0);
    setVal("setBuyLimitMinPts", s.entry_limit_min_buffer_pts ?? 0.5);
    setVal("setSlOrderType", s.sl_order_type || "SL");
    setVal("setSlLimitBufPct", s.sl_limit_buffer_pct ?? 2.0);
    setVal("setNiftyLots", s.nifty_lots ?? 1);
    setVal("setSensexLots", s.sensex_lots ?? 1);
    setVal("setNiftyHedgeMode", s.nifty_hedge_mode || "STRIKE_OFFSET");
    setVal("setNiftyHedgeVal", s.nifty_hedge_value ?? 100);
    setVal("setSensexHedgeMode", s.sensex_hedge_mode || "STRIKE_OFFSET");
    setVal("setSensexHedgeVal", s.sensex_hedge_value ?? 200);
    setVal("setSensexLockStep", s.sensex_lock_step ?? 3000);
    setVal("setSensexLockAmt", s.sensex_lock_amount ?? 1500);
    setVal("setHedgeExitGap", s.square_off_hedge_delay_sec ?? 5.0);
    setVal("setSimFallback", s.simulated_market_fallback ?? false);
    setVal("setOverrideIndex", s.override_active_index || "AUTO");

    // KPI Cards Row 1
    $("kpiIpVal").textContent = snap.public_ip || "Unavailable";
    $("kpiIpSub").textContent = `Source: ${snap.ip_source || "—"}`;
    const f = snap.kotak_funds || {};
    if (f.connected) {
      $("kpiNetVal").textContent = fmtInr(f.net || 0);
      $("kpiNetSub").textContent = `UCC: ${snap.kotak_ucc || "Connected"}`;
      $("kpiMarginVal").textContent = fmtInr(f.margin_used || 0);
      $("kpiMarginSub").textContent = `Cash: ${fmtInr(f.cash || 0)}`;
      $("kpiCollVal").textContent = fmtInr(f.collateral || 0);
      $("kpiCollSub").textContent = "Limits API Live";
    } else {
      $("kpiNetVal").textContent = snap.kotak_logged_in ? "Fetching..." : "Login Required";
      $("kpiNetSub").textContent = `UCC: ${snap.kotak_ucc || "Not Logged In"}`;
      $("kpiMarginVal").textContent = "—";
      $("kpiMarginSub").textContent = f.error ? String(f.error).slice(0, 32) : "Paper / Offline";
      $("kpiCollVal").textContent = "—";
      $("kpiCollSub").textContent = "Limits API";
    }

    // KPI Cards Row 2
    $("kpiNiftyLtp").textContent = snap.nifty_ltp > 0 ? fmtNum(snap.nifty_ltp) : "—";
    $("kpiNiftyAtm").textContent = snap.nifty_atm > 0 ? `ATM: ${snap.nifty_atm} (50 step)` : "ATM: — (50 step)";
    $("kpiSensexLtp").textContent = snap.sensex_ltp > 0 ? fmtNum(snap.sensex_ltp) : "—";
    $("kpiSensexAtm").textContent = snap.sensex_atm > 0 ? `ATM: ${snap.sensex_atm} (100 step)` : "ATM: — (100 step)";

    const nMtm = Number(snap.nifty_mtm || 0);
    const sMtm = Number(snap.sensex_mtm || 0);
    const tMtm = Number(snap.total_mtm || 0);
    $("kpiNiftyMtm").textContent = fmtInr(nMtm, true);
    $("kpiNiftyMtm").className = `kpi-val ${nMtm > 0 ? "pos" : nMtm < 0 ? "neg" : ""}`;
    $("kpiSensexMtm").textContent = fmtInr(sMtm, true);
    $("kpiSensexMtm").className = `kpi-val ${sMtm > 0 ? "pos" : sMtm < 0 ? "neg" : ""}`;
    $("kpiTotalMtm").textContent = fmtInr(tMtm, true);
    $("kpiTotalMtm").className = `kpi-val ${tMtm > 0 ? "pos" : tMtm < 0 ? "neg" : ""}`;

    const openCnt = (snap.legs || []).filter((l) => l.status === "OPEN").length;
    $("kpiOpenLegs").textContent = `Open Legs: ${openCnt}`;
  }

  // ---------- Tab 1: Live Strategy & Positions ----------
  function renderLiveTab(snap) {
    const panel = $("panel-live");
    if (!panel || !snap) return;

    const showSensexLock =
      snap.active_index === "SENSEX" || (Array.isArray(snap.active_indices) && snap.active_indices.includes("SENSEX"));
    let lockHtml = "";
    if (showSensexLock) {
      const sStatus = snap.sensex_locked_out
        ? "LOCKED OUT"
        : snap.sensex_locked_profit > 0
        ? "LOCKED & TRAILING"
        : "ARMED";
      lockHtml = `
        <div class="card">
          <div class="section-head"><h3>🔒 SENSEX Intraday Profit Lock &amp; Trail</h3></div>
          <div class="kpi-grid-4">
            <div class="kpi-card"><span class="kpi-label">Peak SENSEX Profit</span><span class="kpi-val">${esc(fmtInr(snap.sensex_peak_mtm || 0))}</span></div>
            <div class="kpi-card"><span class="kpi-label">Guaranteed Locked Profit</span><span class="kpi-val">${esc(fmtInr(snap.sensex_locked_profit || 0))}</span></div>
            <div class="kpi-card"><span class="kpi-label">Trailing SL Floor</span><span class="kpi-val">${snap.sensex_locked_profit > 0 ? esc(fmtInr(snap.sensex_locked_profit)) : "Not Activated (<₹3k)"}</span></div>
            <div class="kpi-card"><span class="kpi-label">Lock Status</span><span class="kpi-val" style="font-size:15px;">${sStatus}</span></div>
          </div>
        </div>
      `;
    }

    const schedRow = (arr) =>
      (arr || [])
        .map(
          (r) =>
            `<tr><td>${esc(r.type)}</td><td>${esc(r.window)}</td><td>${esc(r.sl_rule)}</td><td><span class="badge badge-muted">${esc(r.status)}</span></td></tr>`
        )
        .join("");

    panel.innerHTML = `
      ${lockHtml}
      <div class="card">
        <div class="section-head">
          <h2>📋 Today's Strategy Legs &amp; Real-Time MTM</h2>
          <a href="/api/csv/live" class="btn btn-sm">📥 Download CSV</a>
        </div>
        <h3 style="margin:4px 0 0; font-size:13.5px;">🔷 NIFTY Strategy Legs</h3>
        ${renderIndexLegsTable(snap.legs, "NIFTY", "No NIFTY trades yet.")}
        <h3 style="margin:8px 0 0; font-size:13.5px;">🔶 SENSEX Strategy Legs</h3>
        ${renderIndexLegsTable(snap.legs, "SENSEX", "No SENSEX trades yet.")}
      </div>

      <div class="card">
        <div class="section-head"><h2>📊 Window-wise P/L (Windows 1 – N)</h2></div>
        <h3 style="margin:0; font-size:13.5px;">🔷 NIFTY Windows</h3>
        ${renderIndexWindowTable(snap.window_pnl_rows, "NIFTY")}
        <h3 style="margin:6px 0 0; font-size:13.5px;">🔶 SENSEX Windows</h3>
        ${renderIndexWindowTable(snap.window_pnl_rows, "SENSEX")}
      </div>

      <div class="card">
        <div class="section-head"><h2>📈 1-Minute Intraday MTM Chart</h2></div>
        <div id="liveMtmChartHost"></div>
      </div>

      <div class="schedule-grid">
        <div class="card">
          <div class="section-head"><h3>🗓️ NIFTY Schedule (Fri / Mon / Tue)</h3></div>
          <div class="table-scroll">
            <table class="data-table">
              <thead><tr><th>Type</th><th>Window</th><th>SL Rule</th><th>Status</th></tr></thead>
              <tbody>${schedRow(snap.schedules?.NIFTY)}</tbody>
            </table>
          </div>
        </div>
        <div class="card">
          <div class="section-head"><h3>🗓️ SENSEX Schedule (Wed / Thu)</h3></div>
          <div class="table-scroll">
            <table class="data-table">
              <thead><tr><th>Type</th><th>Window</th><th>SL Rule</th><th>Status</th></tr></thead>
              <tbody>${schedRow(snap.schedules?.SENSEX)}</tbody>
            </table>
          </div>
        </div>
      </div>
    `;

    renderMtmSvgChart($("liveMtmChartHost"), snap.mtm_history || [], "Live");
  }

  // ---------- Tab 2 & 3: Expiry Option Chain + Payoff + Basket ----------
  async function loadOptionChain(indexName, force = false) {
    const expiry = state.expiryChoice[indexName] || "";
    const strikes = state.strikesRange[indexName] || 10;
    const url = `/api/option-chain?index=${encodeURIComponent(indexName)}&expiry=${encodeURIComponent(expiry)}&strikes=${strikes}&force=${force ? 1 : 0}`;
    const data = await api(url);
    state.chains[indexName] = data;
    if (!state.expiryChoice[indexName] && data.effective_expiry) {
      state.expiryChoice[indexName] = data.effective_expiry;
    }
    if (state.activeTab === (indexName === "NIFTY" ? "nifty_exp" : "sensex_exp")) {
      renderExpiryPanel(indexName);
      await refreshPayoff(indexName);
    }
  }

  async function refreshPayoff(indexName) {
    const snap = state.snapshot;
    const chainWrap = state.chains[indexName];
    const chain = chainWrap && chainWrap.chain;
    const spot = Number((chain && chain.spot) || (indexName === "NIFTY" ? snap?.nifty_ltp : snap?.sensex_ltp) || 25000);
    const dte = Number((chain && chain.dte) ?? 5);

    const rows = (chain && chain.rows) || [];
    const atmRow = rows.find((r) => r.is_atm) || rows[Math.floor(rows.length / 2)];
    const baseIv = atmRow
      ? ((Number(atmRow.ce_iv || 15) + Number(atmRow.pe_iv || 15)) / 2 || 15)
      : 15;

    const ctrl = state.payoffCtrl[indexName];
    if (ctrl.targetDte === null || ctrl.targetDte > Math.max(0.1, dte)) {
      ctrl.targetDte = Math.max(0, Number(dte));
    }

    const res = await api("/api/basket/payoff", {
      method: "POST",
      body: JSON.stringify({
        index_name: indexName,
        spot,
        dte_days: dte,
        iv_pct: baseIv,
        target_dte_days: ctrl.targetDte,
        iv_shift_pct: ctrl.ivShift,
      }),
    });
    ctrl.data = res.payoff;

    const hostStats = $(`payoffStats-${indexName}`);
    const hostSvg = $(`payoffSvg-${indexName}`);
    if (hostStats) renderPayoffStats(hostStats, res.payoff);
    if (hostSvg) renderPayoffSvg(hostSvg, res.payoff, spot);
  }

  function renderPayoffStats(hostEl, p) {
    if (!p) return;
    const net = Number(p.net_premium || 0);
    const netLbl = net >= 0 ? "Net Credit" : "Net Debit";
    const netTxt = fmtInr(Math.abs(net));
    const mp = p.max_profit === null || p.max_profit === undefined ? "Unlimited" : fmtInr(p.max_profit, true);
    const ml = p.max_loss === null || p.max_loss === undefined ? "Unlimited" : fmtInr(p.max_loss, false);
    const bes = (p.breakevens || []).length
      ? p.breakevens.map((b) => Math.round(b).toLocaleString("en-IN")).join(" / ")
      : "—";
    hostEl.innerHTML = `
      <div class="payoff-stat"><div class="lbl">Max Profit</div><div class="val pos">${esc(mp)}</div></div>
      <div class="payoff-stat"><div class="lbl">Max Loss</div><div class="val neg">${esc(ml)}</div></div>
      <div class="payoff-stat"><div class="lbl">POP</div><div class="val">${Number(p.pop || 0).toFixed(1)}%</div></div>
      <div class="payoff-stat"><div class="lbl">${netLbl}</div><div class="val">${esc(netTxt)}</div></div>
      <div class="payoff-stat"><div class="lbl">Breakevens</div><div class="val">${esc(bes)}</div></div>
    `;
  }

  function renderExpiryPanel(indexName) {
    const panelId = indexName === "NIFTY" ? "panel-nifty_exp" : "panel-sensex_exp";
    const panel = $(panelId);
    const snap = state.snapshot;
    if (!panel || !snap) return;

    // Preserve Option Chain scroll position across re-renders!
    const oldOcScroll = panel.querySelector(".oc-scroll");
    const prevScrollTop = oldOcScroll ? oldOcScroll.scrollTop : null;

    const chainWrap = state.chains[indexName];
    const expiries = (chainWrap && chainWrap.expiries) || (indexName === "NIFTY" ? snap.nifty_expiries : snap.sensex_expiries) || [];
    const selectedExp = state.expiryChoice[indexName] || (chainWrap && chainWrap.effective_expiry) || (expiries[0] || "");
    const expSource = (chainWrap && chainWrap.expiry_source) || (indexName === "NIFTY" ? snap.nifty_expiry_source : snap.sensex_expiry_source) || "";
    const strikeCount = state.strikesRange[indexName] || 10;
    const chain = chainWrap && chainWrap.chain;
    const spot = Number((chain && chain.spot) || (indexName === "NIFTY" ? snap.nifty_ltp : snap.sensex_ltp) || 0);
    const atm = Number((chain && chain.atm) || (indexName === "NIFTY" ? snap.nifty_atm : snap.sensex_atm) || 0);
    const rows = (chain && chain.rows) || [];
    const dte = Number((chain && chain.dte) ?? 5);

    const step = indexName === "SENSEX" ? 100 : 50;
    const lotUnit = indexName === "SENSEX" ? 20 : 65;

    // Open basket badges map
    const openBadges = {};
    for (const item of snap.basket || []) {
      if (String(item.index_name).toUpperCase() === indexName && String(item.expiry) === String(selectedExp)) {
        openBadges[`${Number(item.strike)}_${item.option_type}`] = item.side;
      }
    }

    // Build Option Chain tbody with Spot Divider
    const ocRowsHtml = [];
    let spotInserted = false;
    for (const r of rows) {
      const k = Number(r.strike);
      if (!spotInserted && spot > 0 && k > spot) {
        ocRowsHtml.push(`
          <tr class="oc-spot-row">
            <td colspan="7"><span class="spot-pill">Spot price ${fmtNum(spot)}</span></td>
          </tr>
        `);
        spotInserted = true;
      }

      const ceItm = spot > 0 && k < spot ? "oc-itm" : "";
      const peItm = spot > 0 && k > spot ? "oc-itm" : "";
      const isAtm = Number(r.is_atm) || k === atm;
      const ceSide = openBadges[`${k}_CE`];
      const peSide = openBadges[`${k}_PE`];

      const ceChg = Number(r.ce_chg_pct || 0);
      const peChg = Number(r.pe_chg_pct || 0);
      const ceChgHtml = ceChg ? ` <span class="${ceChg >= 0 ? "pos" : "neg"}">(${ceChg >= 0 ? "+" : ""}${ceChg.toFixed(1)}%)</span>` : "";
      const peChgHtml = peChg ? ` <span class="${peChg >= 0 ? "pos" : "neg"}">(${peChg >= 0 ? "+" : ""}${peChg.toFixed(1)}%)</span>` : "";

      const ceOiChg = fmtSignedOi(r.ce_oi_chg);
      const peOiChg = fmtSignedOi(r.pe_oi_chg);

      const fmtBA = (bid, ask, bq, aq) => {
        const b = Number(bid || 0) > 0 ? fmtNum(bid) : "—";
        const a = Number(ask || 0) > 0 ? fmtNum(ask) : "—";
        const tip = `Bid: ${b} (Qty ${Math.round(bq || 0)}) | Ask: ${a} (Qty ${Math.round(aq || 0)})`;
        return `<div class="oc-ba" title="${esc(tip)}"><span class="oc-bid">${b}</span> / <span class="oc-ask">${a}</span></div>`;
      };

      ocRowsHtml.push(`
        <tr class="oc-data-row ${isAtm ? "oc-atm" : ""}">
          <td class="${ceItm}">${esc(fmtOi(r.ce_oi))}${ceOiChg ? `<br/><small class="pos">${esc(ceOiChg)}</small>` : ""}</td>
          <td class="${ceItm}">${Number(r.ce_delta || 0).toFixed(2)} <small style="color:var(--text-muted)">(${Number(r.ce_iv || 0).toFixed(1)}%)</small></td>
          <td class="${ceItm}">
            <div class="ltp-cell-inner">
              <span class="oc-hover-actions ${ceSide ? "has-open" : ""}">
                ${ceSide ? `<span class="open-badge ${ceSide === "B" ? "open-badge-b" : "open-badge-s"}">${ceSide}</span>` : ""}
                <button class="bs-btn bs-btn-b" data-oc-add="${indexName}" data-strike="${k}" data-opt="CE" data-side="B" title="Add Buy Call">B</button>
                <button class="bs-btn bs-btn-s" data-oc-add="${indexName}" data-strike="${k}" data-opt="CE" data-side="S" title="Add Sell Call">S</button>
              </span>
              <div style="text-align:right;">
                <div><strong>${fmtNum(r.ce_ltp)}</strong>${ceChgHtml}</div>
                ${fmtBA(r.ce_bid, r.ce_ask, r.ce_bid_qty, r.ce_ask_qty)}
              </div>
            </div>
          </td>
          <td class="oc-strike">${k}${isAtm ? ` <small style="color:var(--primary)">ATM</small>` : ""}</td>
          <td class="${peItm}">
            <div class="ltp-cell-inner">
              <div style="text-align:left;">
                <div><strong>${fmtNum(r.pe_ltp)}</strong>${peChgHtml}</div>
                ${fmtBA(r.pe_bid, r.pe_ask, r.pe_bid_qty, r.pe_ask_qty)}
              </div>
              <span class="oc-hover-actions ${peSide ? "has-open" : ""}">
                <button class="bs-btn bs-btn-b" data-oc-add="${indexName}" data-strike="${k}" data-opt="PE" data-side="B" title="Add Buy Put">B</button>
                <button class="bs-btn bs-btn-s" data-oc-add="${indexName}" data-strike="${k}" data-opt="PE" data-side="S" title="Add Sell Put">S</button>
                ${peSide ? `<span class="open-badge ${peSide === "B" ? "open-badge-b" : "open-badge-s"}">${peSide}</span>` : ""}
              </span>
            </div>
          </td>
          <td class="${peItm}">${Number(r.pe_delta || 0).toFixed(2)} <small style="color:var(--text-muted)">(${Number(r.pe_iv || 0).toFixed(1)}%)</small></td>
          <td class="${peItm}">${esc(fmtOi(r.pe_oi))}${peOiChg ? `<br/><small class="pos">${esc(peOiChg)}</small>` : ""}</td>
        </tr>
      `);
    }
    if (!spotInserted && rows.length && spot > 0) {
      ocRowsHtml.push(`<tr class="oc-spot-row"><td colspan="7"><span class="spot-pill">Spot price ${fmtNum(spot)}</span></td></tr>`);
    }

    // Basket legs for this index
    const basketLegs = (snap.basket || []).filter((b) => String(b.index_name).toUpperCase() === indexName);
    const s = snap.settings || {};
    const bufPct = Number(s.entry_limit_buffer_pct ?? 2.0);
    const minPts = Number(s.entry_limit_min_buffer_pts ?? 0.5);

    const basketRowsHtml = basketLegs
      .map((item) => {
        const autoLmt = computeMarketableLimit(item.ltp || 0, item.side, bufPct, minPts);
        const sideB = item.side === "B";
        return `
          <div class="basket-row" data-basket-id="${esc(item.id)}">
            <div>
              <div><strong style="font-size:12px;"><code>${esc(item.symbol)}</code></strong></div>
              <div style="font-size:11px; color:var(--text-muted);">LTP: ₹${fmtNum(item.ltp)}</div>
            </div>
            <button class="btn btn-xs ${sideB ? "bs-btn-b" : "bs-btn-s"}" style="color:#fff; border:none;" data-bs-toggle="${esc(item.id)}" data-side="${item.side}">
              ${sideB ? "B (Buy)" : "S (Sell)"}
            </button>
            <div class="stepper">
              <button class="btn btn-xs" data-strike-step="${esc(item.id)}" data-delta="${-step}">-</button>
              <input type="number" step="${step}" value="${item.strike}" data-basket-field="strike" data-id="${esc(item.id)}" />
              <button class="btn btn-xs" data-strike-step="${esc(item.id)}" data-delta="${step}">+</button>
            </div>
            <select data-basket-field="option_type" data-id="${esc(item.id)}">
              <option value="CE" ${item.option_type === "CE" ? "selected" : ""}>CE</option>
              <option value="PE" ${item.option_type === "PE" ? "selected" : ""}>PE</option>
            </select>
            <select data-basket-field="expiry" data-id="${esc(item.id)}">
              ${expiries.map((ex) => `<option value="${esc(ex)}" ${ex === item.expiry ? "selected" : ""}>${esc(ex)}</option>`).join("")}
            </select>
            <div class="stepper">
              <button class="btn btn-xs" data-lots-step="${esc(item.id)}" data-delta="-1">-</button>
              <input type="number" min="1" max="100" value="${item.lots}" data-basket-field="lots" data-id="${esc(item.id)}" title="Qty: ${item.lots * lotUnit}" />
              <button class="btn btn-xs" data-lots-step="${esc(item.id)}" data-delta="1">+</button>
            </div>
            <div>
              ${
                item.auto_limit
                  ? `<div style="font-size:11px; color:var(--text-muted);">Auto: ₹${fmtNum(autoLmt)}</div>`
                  : `<input type="number" step="0.05" value="${Number(item.custom_price ?? autoLmt)}" data-basket-field="custom_price" data-id="${esc(item.id)}" />`
              }
              <label class="checkbox-row" style="font-size:11px; margin-top:2px;">
                <input type="checkbox" ${item.auto_limit ? "checked" : ""} data-basket-field="auto_limit" data-id="${esc(item.id)}" />
                Auto Limit
              </label>
            </div>
            <button class="btn btn-xs" data-basket-del="${esc(item.id)}" title="Remove leg">✕</button>
          </div>
        `;
      })
      .join("");

    const ctrl = state.payoffCtrl[indexName];
    const tgtDteVal = ctrl.targetDte !== null ? ctrl.targetDte : dte;
    const isLiveMode = snap.trade_mode === "LIVE";
    const placeDisabled = isLiveMode && !snap.kotak_logged_in;
    const availMargin = snap.kotak_funds?.connected ? fmtInr(snap.kotak_funds.net || 0) : "Paper / Offline";

    const resMsgs = state.basketResult[indexName];
    const resBanner = resMsgs && resMsgs.length
      ? `<div class="banner banner-info" style="flex-direction:column; align-items:flex-start;">
           ${resMsgs.map((m) => `<div>${esc(m)}</div>`).join("")}
         </div>`
      : "";

    panel.innerHTML = `
      <div class="card">
        <div class="expiry-toolbar">
          <div class="field">
            <label>Select ${esc(indexName)} Expiry</label>
            <select id="expSelect-${indexName}">
              ${expiries.map((ex) => `<option value="${esc(ex)}" ${ex === selectedExp ? "selected" : ""}>${esc(ex)}</option>`).join("")}
            </select>
          </div>
          <div class="field">
            <label>Strikes Around ATM</label>
            <select id="expStrikes-${indexName}">
              ${[8, 10, 12, 15].map((n) => `<option value="${n}" ${n === strikeCount ? "selected" : ""}>±${n} Strikes</option>`).join("")}
            </select>
          </div>
          <div class="field">
            <label>Expiry Source</label>
            <div class="badge badge-muted" style="justify-content:center; padding:6px;">${esc(expSource || "Schedule")}</div>
          </div>
          <button class="btn" id="btnRefreshChain-${indexName}">🔄 Refresh Chain</button>
        </div>
      </div>

      <div class="expiry-split">
        <!-- Left: Option Chain -->
        <div class="card">
          <div class="chain-meta-bar">
            <span>Exp: <strong>${esc(selectedExp)}</strong> (${dte} DTE)</span>
            <span>Spot: <strong>${fmtNum(spot)}</strong></span>
            <span>ATM: <strong>${atm}</strong></span>
            <span>Straddle: <strong>₹${fmtNum(chain?.straddle_prem || 0)}</strong></span>
            <span>PCR: <strong>${Number(chain?.pcr || 0).toFixed(2)}</strong></span>
            <span>Max Pain: <strong>${chain?.max_pain || atm}</strong></span>
          </div>
          <div class="oc-scroll">
            ${
              rows.length
                ? `<table class="oc-table">
                    <thead>
                      <tr>
                        <th>Call OI (Chg)</th>
                        <th>Call Δ (IV)</th>
                        <th>Call LTP<br/><small style="font-weight:500;">Bid / Ask</small></th>
                        <th>Strike</th>
                        <th>Put LTP<br/><small style="font-weight:500;">Bid / Ask</small></th>
                        <th>Put Δ (IV)</th>
                        <th>Put OI (Chg)</th>
                      </tr>
                    </thead>
                    <tbody>${ocRowsHtml.join("")}</tbody>
                  </table>`
                : `<div style="padding:30px; text-align:center; color:var(--text-muted);">Loading ${esc(indexName)} Option Chain...</div>`
            }
          </div>
        </div>

        <!-- Right: Payoff Chart (Top) + Basket (Bottom) -->
        <div class="expiry-right">
          <div class="card">
            <div class="section-head">
              <h3>📈 ${esc(indexName)} Live Payoff Chart</h3>
              <span class="kpi-sub">Green: Profit • Red: Loss • Dashed Blue: Target T+0</span>
            </div>
            <div id="payoffStats-${indexName}" class="payoff-stats"></div>
            <div id="payoffSvg-${indexName}"></div>
            <div class="payoff-sliders">
              <div class="slider-box">
                <div class="slider-head"><span>Target Days Left (Today → Expiry)</span><strong id="lblTgtDte-${indexName}">${Number(tgtDteVal).toFixed(1)}</strong></div>
                <input id="rngTgtDte-${indexName}" type="range" min="0" max="${Math.max(1, dte)}" step="0.5" value="${tgtDteVal}" />
              </div>
              <div class="slider-box">
                <div class="slider-head"><span>Change IV (%)</span><strong id="lblIvShift-${indexName}">${Number(ctrl.ivShift).toFixed(1)}%</strong></div>
                <input id="rngIvShift-${indexName}" type="range" min="-20" max="30" step="0.5" value="${ctrl.ivShift}" />
              </div>
            </div>
          </div>

          <div class="card">
            <div class="section-head">
              <h3>🧺 ${esc(indexName)} Strategy Basket (${basketLegs.length} legs)</h3>
              <button class="btn btn-sm" id="btnRefreshBasket-${indexName}">🔄 Refresh Basket LTP</button>
            </div>
            <details>
              <summary style="cursor:pointer; font-size:12px; font-weight:600; color:var(--primary);">➕ Quick Add Strike to Basket (or hover any strike &amp; click B / S)</summary>
              <div style="display:grid; grid-template-columns:1fr 0.7fr 0.7fr 1.2fr 0.7fr auto; gap:6px; margin-top:8px; align-items:end;">
                <div class="field"><label>Strike</label><input id="qaStrike-${indexName}" type="number" step="${step}" value="${atm || (indexName === "SENSEX" ? 84000 : 25000)}" /></div>
                <div class="field"><label>Type</label><select id="qaOpt-${indexName}"><option>CE</option><option>PE</option></select></div>
                <div class="field"><label>Side</label><select id="qaSide-${indexName}"><option value="S">S (Sell)</option><option value="B">B (Buy)</option></select></div>
                <div class="field"><label>Expiry</label><select id="qaExp-${indexName}">${expiries.map((ex) => `<option value="${esc(ex)}" ${ex === selectedExp ? "selected" : ""}>${esc(ex)}</option>`).join("")}</select></div>
                <div class="field"><label>Lots</label><input id="qaLots-${indexName}" type="number" min="1" max="100" value="1" /></div>
                <button class="btn btn-primary btn-sm" id="btnQuickAdd-${indexName}">➕ Add</button>
              </div>
            </details>

            ${resBanner}

            <div class="basket-legs">
              ${
                basketLegs.length
                  ? basketRowsHtml
                  : `<div class="kpi-sub" style="padding:10px 0;">Basket is empty. Hover any strike in Option Chain and click <strong>B</strong> or <strong>S</strong>.</div>`
              }
            </div>

            <div class="basket-footer">
              <div style="display:flex; align-items:center; gap:6px;">
                <input id="bulkLots-${indexName}" type="number" min="1" max="100" value="1" style="width:68px;" />
                <button class="btn btn-sm" id="btnApplyLots-${indexName}">Apply Lots</button>
                <span class="kpi-sub">Margin: <strong>${esc(availMargin)}</strong></span>
              </div>
              <div style="display:flex; gap:8px;">
                <button class="btn btn-sm" id="btnClearBasket-${indexName}">🧹 Clear</button>
                <button class="btn btn-primary btn-sm" id="btnPlaceBasket-${indexName}" ${placeDisabled || !basketLegs.length ? "disabled" : ""}>
                  🚀 Place Orders (${esc(snap.trade_mode)})
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>
    `;

    // Restore Option Chain scroll position
    if (prevScrollTop !== null) {
      const newOc = panel.querySelector(".oc-scroll");
      if (newOc) newOc.scrollTop = prevScrollTop;
    }

    // Wire events for this Expiry panel
    wireExpiryEvents(indexName);

    // Draw payoff if cached
    if (ctrl.data) {
      renderPayoffStats($(`payoffStats-${indexName}`), ctrl.data);
      renderPayoffSvg($(`payoffSvg-${indexName}`), ctrl.data, spot);
    }
  }

  function wireExpiryEvents(indexName) {
    $(`expSelect-${indexName}`)?.addEventListener("change", (e) => {
      state.expiryChoice[indexName] = e.target.value;
      loadOptionChain(indexName, false).catch((err) => toast(err.message, "err"));
    });
    $(`expStrikes-${indexName}`)?.addEventListener("change", (e) => {
      state.strikesRange[indexName] = Number(e.target.value || 10);
      loadOptionChain(indexName, false).catch((err) => toast(err.message, "err"));
    });
    $(`btnRefreshChain-${indexName}`)?.addEventListener("click", () => {
      loadOptionChain(indexName, true).catch((err) => toast(err.message, "err"));
    });

    const panel = $(indexName === "NIFTY" ? "panel-nifty_exp" : "panel-sensex_exp");
    if (!panel) return;

    // Hover B / S buttons inside Option Chain — zero page jump!
    panel.querySelectorAll("[data-oc-add]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const strike = Number(btn.getAttribute("data-strike"));
        const opt = btn.getAttribute("data-opt");
        const side = btn.getAttribute("data-side");
        const exp = state.expiryChoice[indexName] || "";
        try {
          const res = await api("/api/basket/add", {
            method: "POST",
            body: JSON.stringify({ index_name: indexName, expiry: exp, strike, option_type: opt, side }),
          });
          state.snapshot = res.snapshot;
          renderExpiryPanel(indexName);
          await refreshPayoff(indexName);
          toast(`Added ${side} ${indexName} ${strike} ${opt}`, "ok");
        } catch (err) {
          toast(err.message, "err");
        }
      });
    });

    // Quick Add
    $(`btnQuickAdd-${indexName}`)?.addEventListener("click", async () => {
      const strike = Number($(`qaStrike-${indexName}`).value);
      const option_type = $(`qaOpt-${indexName}`).value;
      const side = $(`qaSide-${indexName}`).value;
      const expiry = $(`qaExp-${indexName}`).value;
      const lots = Number($(`qaLots-${indexName}`).value || 1);
      try {
        const res = await api("/api/basket/add", {
          method: "POST",
          body: JSON.stringify({ index_name: indexName, expiry, strike, option_type, side, lots }),
        });
        state.snapshot = res.snapshot;
        renderExpiryPanel(indexName);
        await refreshPayoff(indexName);
      } catch (err) {
        toast(err.message, "err");
      }
    });

    // Basket row actions
    panel.querySelectorAll("[data-bs-toggle]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const item_id = btn.getAttribute("data-bs-toggle");
        const nextSide = btn.getAttribute("data-side") === "B" ? "S" : "B";
        const res = await api("/api/basket/update", {
          method: "POST",
          body: JSON.stringify({ item_id, side: nextSide }),
        });
        state.snapshot = res.snapshot;
        renderExpiryPanel(indexName);
        await refreshPayoff(indexName);
      });
    });

    panel.querySelectorAll("[data-strike-step]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const item_id = btn.getAttribute("data-strike-step");
        const delta = Number(btn.getAttribute("data-delta"));
        const leg = (state.snapshot?.basket || []).find((x) => x.id === item_id);
        if (!leg) return;
        const res = await api("/api/basket/update", {
          method: "POST",
          body: JSON.stringify({ item_id, strike: Number(leg.strike) + delta }),
        });
        state.snapshot = res.snapshot;
        renderExpiryPanel(indexName);
        await refreshPayoff(indexName);
      });
    });

    panel.querySelectorAll("[data-lots-step]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const item_id = btn.getAttribute("data-lots-step");
        const delta = Number(btn.getAttribute("data-delta"));
        const leg = (state.snapshot?.basket || []).find((x) => x.id === item_id);
        if (!leg) return;
        const res = await api("/api/basket/update", {
          method: "POST",
          body: JSON.stringify({ item_id, lots: Math.max(1, Number(leg.lots) + delta) }),
        });
        state.snapshot = res.snapshot;
        renderExpiryPanel(indexName);
        await refreshPayoff(indexName);
      });
    });

    panel.querySelectorAll("[data-basket-field]").forEach((el) => {
      el.addEventListener("change", async () => {
        const item_id = el.getAttribute("data-id");
        const field = el.getAttribute("data-basket-field");
        const value = el.type === "checkbox" ? el.checked : el.type === "number" ? Number(el.value) : el.value;
        const res = await api("/api/basket/update", {
          method: "POST",
          body: JSON.stringify({ item_id, [field]: value }),
        });
        state.snapshot = res.snapshot;
        renderExpiryPanel(indexName);
        await refreshPayoff(indexName);
      });
    });

    panel.querySelectorAll("[data-basket-del]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const item_id = btn.getAttribute("data-basket-del");
        const res = await api("/api/basket/remove", {
          method: "POST",
          body: JSON.stringify({ item_id }),
        });
        state.snapshot = res.snapshot;
        renderExpiryPanel(indexName);
        await refreshPayoff(indexName);
      });
    });

    $(`btnRefreshBasket-${indexName}`)?.addEventListener("click", async () => {
      const res = await api("/api/basket/refresh", { method: "POST", body: JSON.stringify({ index_name: indexName }) });
      state.snapshot = res.snapshot;
      renderExpiryPanel(indexName);
      await refreshPayoff(indexName);
    });

    $(`btnApplyLots-${indexName}`)?.addEventListener("click", async () => {
      const lots = Number($(`bulkLots-${indexName}`).value || 1);
      const res = await api("/api/basket/bulk-lots", {
        method: "POST",
        body: JSON.stringify({ lots, index_name: indexName }),
      });
      state.snapshot = res.snapshot;
      renderExpiryPanel(indexName);
      await refreshPayoff(indexName);
    });

    $(`btnClearBasket-${indexName}`)?.addEventListener("click", async () => {
      const res = await api("/api/basket/clear", {
        method: "POST",
        body: JSON.stringify({ index_name: indexName }),
      });
      state.snapshot = res.snapshot;
      state.basketResult[indexName] = null;
      renderExpiryPanel(indexName);
      await refreshPayoff(indexName);
    });

    $(`btnPlaceBasket-${indexName}`)?.addEventListener("click", async () => {
      try {
        const res = await api("/api/basket/execute", {
          method: "POST",
          body: JSON.stringify({ index_name: indexName }),
        });
        state.snapshot = res.snapshot;
        state.basketResult[indexName] = res.messages || [];
        renderExpiryPanel(indexName);
        toast(`Executed ${indexName} basket orders`, "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    });

    // Payoff Sliders
    let payoffTimer = null;
    const schedulePayoff = () => {
      clearTimeout(payoffTimer);
      payoffTimer = setTimeout(() => refreshPayoff(indexName).catch(() => {}), 80);
    };
    $(`rngTgtDte-${indexName}`)?.addEventListener("input", (e) => {
      const v = Number(e.target.value);
      state.payoffCtrl[indexName].targetDte = v;
      $(`lblTgtDte-${indexName}`).textContent = v.toFixed(1);
      schedulePayoff();
    });
    $(`rngIvShift-${indexName}`)?.addEventListener("input", (e) => {
      const v = Number(e.target.value);
      state.payoffCtrl[indexName].ivShift = v;
      $(`lblIvShift-${indexName}`).textContent = `${v.toFixed(1)}%`;
      schedulePayoff();
    });
  }

  // ---------- Tab 4: Backtest ----------
  function renderBacktestTab() {
    const panel = $("panel-backtest");
    if (!panel) return;
    const snap = state.snapshot || {};
    const istToday = (snap.now_ist || "").split(" ")[0] || new Date().toISOString().slice(0, 10);
    const s = snap.settings || {};

    const bt = state.backtest || snap.backtest || null;
    const prevDate = $("btDate")?.value || istToday;
    const prevIdx = $("btIndex")?.value || "BOTH";
    const prevN = $("btNiftyLots")?.value || s.nifty_lots || 1;
    const prevS = $("btSensexLots")?.value || s.sensex_lots || 1;

    let resultHtml = `<div class="banner banner-info">Click <strong>🚀 Backtest Trade</strong> above (or <strong>⏪ Backtest Today</strong> in the header) to simulate today's trades minute-by-minute.</div>`;
    if (bt) {
      const legs = bt.legs || [];
      const closed = legs.filter((l) => l.role === "STRADDLE" && l.status !== "OPEN");
      const wins = closed.filter((l) => Number(l.mtm || 0) > 0).length;
      const slHits = closed.filter((l) => String(l.exit_reason || "").includes("SL")).length;
      const winRate = closed.length ? ((wins / closed.length) * 100).toFixed(1) : "0.0";

      const spotCards = Object.entries(bt.spot_summary || {})
        .map(
          ([idx, sp]) => `
            <div class="kpi-card">
              <span class="kpi-label">${esc(idx)} Spot Range</span>
              <span class="kpi-val" style="font-size:15px;">O:${fmtNum(sp.open)} → C:${fmtNum(sp.close)}</span>
              <span class="kpi-sub">H: ${fmtNum(sp.high)} | L: ${fmtNum(sp.low)}</span>
            </div>
          `
        )
        .join("");

      resultHtml = `
        <div class="kpi-grid-3">${spotCards}</div>
        <div class="banner banner-ok">
          <span>Backtest: <strong>${esc(bt.date)} (${esc(bt.weekday)})</strong> • Data Source: <strong>${esc(bt.data_source)}</strong> • Win Rate: <strong>${winRate}% (${wins}/${closed.length})</strong> • SL Hits: <strong>${slHits}</strong></span>
          <a href="/api/csv/backtest" class="btn btn-sm">📥 Backtest CSV</a>
        </div>
        <div class="kpi-grid-3">
          <div class="kpi-card"><span class="kpi-label">NIFTY Backtest P/L</span><span class="kpi-val ${bt.nifty_mtm >= 0 ? "pos" : "neg"}">${esc(fmtInr(bt.nifty_mtm, true))}</span></div>
          <div class="kpi-card"><span class="kpi-label">SENSEX Backtest P/L</span><span class="kpi-val ${bt.sensex_mtm >= 0 ? "pos" : "neg"}">${esc(fmtInr(bt.sensex_mtm, true))}</span></div>
          <div class="kpi-card"><span class="kpi-label">Total Backtest P/L</span><span class="kpi-val ${bt.total_mtm >= 0 ? "pos" : "neg"}">${esc(fmtInr(bt.total_mtm, true))}</span></div>
        </div>
        ${
          bt.sensex_peak_mtm > 0
            ? `<div class="banner banner-info">🔒 SENSEX Lock &amp; Trail — Peak: <strong>${esc(fmtInr(bt.sensex_peak_mtm))}</strong> | Locked Floor: <strong>${esc(fmtInr(bt.sensex_locked_profit))}</strong> | Locked Out: <strong>${bt.sensex_locked_out ? "YES" : "NO"}</strong></div>`
            : ""
        }
        <div class="card">
          <h3>🔷 NIFTY Backtest Trades</h3>
          ${renderIndexLegsTable(legs, "NIFTY", "No NIFTY trades simulated.")}
          <h3 style="margin-top:8px;">🔶 SENSEX Backtest Trades</h3>
          ${renderIndexLegsTable(legs, "SENSEX", "No SENSEX trades simulated.")}
        </div>
        <div class="card">
          <h3>📊 Backtest Window-wise P/L</h3>
          <h4>🔷 NIFTY Windows</h4>
          ${renderIndexWindowTable(bt.window_pnl_rows, "NIFTY")}
          <h4>🔶 SENSEX Windows</h4>
          ${renderIndexWindowTable(bt.window_pnl_rows, "SENSEX")}
        </div>
        <div class="card">
          <h3>📈 Backtest 1-Minute MTM Curve</h3>
          <div id="btMtmChartHost"></div>
        </div>
        ${
          (bt.notes || []).length
            ? `<div class="card"><h3>ℹ️ Simulation Notes</h3><ul style="margin:0; padding-left:18px;">${bt.notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul></div>`
            : ""
        }
      `;
    }

    panel.innerHTML = `
      <div class="card">
        <div class="section-head">
          <h2>⏪ Intraday Strategy Backtester</h2>
          <span class="kpi-sub">Simulates 09:16 Hedge + Windows #1–N using 1-minute historical data &amp; BS option pricing</span>
        </div>
        <div style="display:grid; grid-template-columns:1.2fr 1fr 0.8fr 0.8fr auto; gap:10px; align-items:end;">
          <div class="field"><label>Backtest Date</label><input id="btDate" type="date" value="${esc(prevDate)}" /></div>
          <div class="field">
            <label>Index Choice</label>
            <select id="btIndex">
              ${["BOTH", "NIFTY", "SENSEX", "AUTO"].map((x) => `<option value="${x}" ${x === prevIdx ? "selected" : ""}>${x}</option>`).join("")}
            </select>
          </div>
          <div class="field"><label>NIFTY Lots</label><input id="btNiftyLots" type="number" min="1" max="50" value="${esc(prevN)}" /></div>
          <div class="field"><label>SENSEX Lots</label><input id="btSensexLots" type="number" min="1" max="50" value="${esc(prevS)}" /></div>
          <button id="btnRunBacktest" class="btn btn-primary" ${state.backtestBusy ? "disabled" : ""}>
            ${state.backtestBusy ? "⏳ Running..." : "🚀 Backtest Trade"}
          </button>
        </div>
      </div>
      ${resultHtml}
    `;

    $("btnRunBacktest")?.addEventListener("click", () => runBacktestAction(false));
    if (bt && $("btMtmChartHost")) {
      renderMtmSvgChart($("btMtmChartHost"), bt.mtm_history || [], bt.date || "Backtest");
    }
  }

  async function runBacktestAction(useTodayDefaults = false) {
    const snap = state.snapshot || {};
    const istToday = (snap.now_ist || "").split(" ")[0] || new Date().toISOString().slice(0, 10);
    const s = snap.settings || {};
    const payload = useTodayDefaults
      ? {
          date: istToday,
          index_choice: "BOTH",
          nifty_lots: Number(s.nifty_lots || 1),
          sensex_lots: Number(s.sensex_lots || 1),
        }
      : {
          date: $("btDate")?.value || istToday,
          index_choice: $("btIndex")?.value || "BOTH",
          nifty_lots: Number($("btNiftyLots")?.value || s.nifty_lots || 1),
          sensex_lots: Number($("btSensexLots")?.value || s.sensex_lots || 1),
        };

    state.backtestBusy = true;
    switchTab("backtest");
    renderBacktestTab();
    try {
      const res = await api("/api/backtest", { method: "POST", body: JSON.stringify(payload) });
      state.backtest = res.backtest;
      toast(`Backtest complete (${res.backtest?.date || payload.date})`, "ok");
    } catch (err) {
      toast(`Backtest error: ${err.message}`, "err");
    } finally {
      state.backtestBusy = false;
      renderBacktestTab();
    }
  }

  // ---------- Tab 5: Broker & Orders ----------
  async function loadBrokerBook() {
    try {
      state.brokerBook = await api("/api/broker-book");
      renderBrokerTab();
    } catch (err) {
      toast(err.message, "err");
    }
  }

  function renderDictTable(rows, emptyMsg) {
    if (!rows || !rows.length) return `<div class="kpi-sub">${esc(emptyMsg)}</div>`;
    const cols = Object.keys(rows[0]);
    return `
      <div class="table-scroll">
        <table class="data-table">
          <thead><tr>${cols.map((c) => `<th>${esc(c)}</th>`).join("")}</tr></thead>
          <tbody>
            ${rows.map((r) => `<tr>${cols.map((c) => `<td>${esc(r[c] ?? "")}</td>`).join("")}</tr>`).join("")}
          </tbody>
        </table>
      </div>
    `;
  }

  function renderBrokerTab() {
    const panel = $("panel-broker");
    if (!panel) return;
    const snap = state.snapshot || {};
    const book = state.brokerBook || { mode: snap.trade_mode, paper_orders: snap.paper_orders || [], orders: [], positions: [] };

    const content =
      book.mode === "LIVE"
        ? `
          <div class="card">
            <div class="section-head"><h3>🔴 Kotak Neo Order Report</h3></div>
            ${renderDictTable(book.orders, "No orders found in Kotak order book (or not logged in).")}
          </div>
          <div class="card">
            <div class="section-head"><h3>🔴 Kotak Neo Net Positions</h3></div>
            ${renderDictTable(book.positions, "No net positions found in Kotak position book.")}
          </div>
        `
        : `
          <div class="card">
            <div class="section-head"><h3>🧪 Paper Order Book</h3></div>
            ${renderDictTable(book.paper_orders, "No paper orders placed yet.")}
          </div>
        `;

    panel.innerHTML = `
      <div class="card">
        <div class="section-head">
          <h2>🧾 Orders &amp; Broker Positions (${esc(book.mode || snap.trade_mode || "PAPER")})</h2>
          <button id="btnRefreshBroker" class="btn btn-sm">🔄 Refresh Broker Book</button>
        </div>
      </div>
      ${content}
    `;
    $("btnRefreshBroker")?.addEventListener("click", loadBrokerBook);
  }

  // ---------- Tab 6: Logs ----------
  function renderLogsTab(snap) {
    const panel = $("panel-logs");
    if (!panel) return;
    const logs = (snap && snap.logs) || [];
    panel.innerHTML = `
      <div class="card">
        <div class="section-head">
          <h2>📜 Execution Logs</h2>
          <span class="badge badge-muted">${logs.length} lines</span>
        </div>
        <div class="logs-box">${esc(logs.join("\n") || "No logs yet.")}</div>
      </div>
    `;
  }

  // ---------- Tab 7: Strategy Rules ----------
  function renderRulesTab() {
    const panel = $("panel-rules");
    if (!panel) return;
    panel.innerHTML = `
      <div class="card">
        <h2>📘 Darshan Straddle Strategy &amp; Order Rules</h2>
        <div class="table-scroll">
          <table class="data-table">
            <thead><tr><th>Rule</th><th>NIFTY (Fri / Mon / Tue)</th><th>SENSEX (Wed / Thu)</th></tr></thead>
            <tbody>
              <tr><td>Lot Size / Strike Step</td><td>65 qty / lot • 50 pts</td><td>20 qty / lot • 100 pts</td></tr>
              <tr><td>09:16 Hedge Buy</td><td>+1000 CE / -1000 PE (Exit 15:17)</td><td>+1000 CE / -1000 PE (Exit 15:17)</td></tr>
              <tr><td>Straddle Windows</td><td>6 × 1-Hour Windows (09:17 – 15:16)</td><td>4 Windows (09:17-10:30, 10:35-12:30, 12:35-13:30, 13:35-15:15)</td></tr>
              <tr><td>Initial Leg SL</td><td>Leg 1 SL: +20 pts (fixed points)</td><td>Leg 1 SL: +40 pts (fixed points)</td></tr>
              <tr><td>Remaining Leg SL</td><td>Leg 2 SL: +20% (after 1st leg SL)</td><td>Leg 2 SL: +20% (after 1st leg SL)</td></tr>
              <tr><td>Reversal Trigger</td><td>Both SLs hit? Re-enter at SPOT == Initial ATM</td><td>No reversal (4 scheduled windows)</td></tr>
              <tr><td>Profit Lock &amp; Trail</td><td>None (per-window management)</td><td>Reach ₹3,000 -> Lock ₹1,500; every +₹1k -> Trail +₹500; Exit if MTM ≤ Locked</td></tr>
              <tr><td>Kotak Order Types</td><td>Entry: Marketable Limit Sell (LTP − buf) + Resting Broker SL Buy</td><td>Exit: Configurable L (LTP + buf%) or MKT (Market)</td></tr>
            </tbody>
          </table>
        </div>
      </div>
    `;
  }

  // ---------- Tab Switching & Refresh Loop ----------
  function switchTab(tabName) {
    state.activeTab = tabName;
    localStorage.setItem("ds_active_tab", tabName);
    document.querySelectorAll(".tab-btn").forEach((b) => {
      b.classList.toggle("active", b.getAttribute("data-tab") === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `panel-${tabName}`);
    });
    renderActiveTab();
  }

  function renderActiveTab() {
    const snap = state.snapshot;
    if (!snap) return;
    if (state.activeTab === "live") {
      renderLiveTab(snap);
    } else if (state.activeTab === "nifty_exp") {
      if (!state.chains.NIFTY) loadOptionChain("NIFTY", false).catch(() => {});
      renderExpiryPanel("NIFTY");
    } else if (state.activeTab === "sensex_exp") {
      if (!state.chains.SENSEX) loadOptionChain("SENSEX", false).catch(() => {});
      renderExpiryPanel("SENSEX");
    } else if (state.activeTab === "backtest") {
      renderBacktestTab();
    } else if (state.activeTab === "broker") {
      if (!state.brokerBook) loadBrokerBook();
      else renderBrokerTab();
    } else if (state.activeTab === "logs") {
      renderLogsTab(snap);
    } else if (state.activeTab === "rules") {
      renderRulesTab();
    }
  }

  async function fetchSnapshot(refreshMarket = false) {
    if (state.snapshotBusy && !refreshMarket) return;
    state.snapshotBusy = true;
    try {
      const snap = await api(`/api/snapshot?refresh=${refreshMarket ? 1 : 0}`, { timeoutMs: 35000 });
      state.snapshot = snap;
      syncHeaderAndSidebar(snap);
      // Avoid tearing down DOM on Expiry tabs if user is actively editing a basket input!
      const editingExpiry =
        (state.activeTab === "nifty_exp" || state.activeTab === "sensex_exp") &&
        document.activeElement &&
        document.activeElement.closest(".basket-row, .expiry-right");
      if (state.activeTab === "nifty_exp" && !editingExpiry) {
        loadOptionChain("NIFTY", false).catch(() => {});
      } else if (state.activeTab === "sensex_exp" && !editingExpiry) {
        loadOptionChain("SENSEX", false).catch(() => {});
      } else if (state.activeTab !== "nifty_exp" && state.activeTab !== "sensex_exp" && state.activeTab !== "backtest") {
        renderActiveTab();
      }
    } catch (err) {
      console.error("Snapshot error:", err);
    } finally {
      state.snapshotBusy = false;
    }
  }

  function startAutoPoll() {
    clearInterval(state.pollTimer);
    if (!$("autoRefreshToggle")?.checked) return;
    state.pollTimer = setInterval(() => {
      if (!document.hidden && $("autoRefreshToggle")?.checked) {
        fetchSnapshot(false);
      }
    }, 2000);
  }

  // ---------- Wire Global Controls ----------
  function initListeners() {
    applyTheme(localStorage.getItem("ds_theme") || "Light");
    $("uiThemeSelect")?.addEventListener("change", (e) => applyTheme(e.target.value));

    $("btnCollapseSidebar")?.addEventListener("click", () => $("sidebar")?.classList.add("collapsed"));
    $("btnShowSidebar")?.addEventListener("click", () => $("sidebar")?.classList.toggle("collapsed"));

    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.getAttribute("data-tab")));
    });

    // Settings auto-save
    const settingIds = [
      "setTradeMode", "setStrategyIndex", "setProductType", "setExitOrderType",
      "setBuyLimitBufPct", "setBuyLimitMinPts", "setSlOrderType", "setSlLimitBufPct",
      "setNiftyLots", "setSensexLots", "setNiftyHedgeMode", "setNiftyHedgeVal",
      "setSensexHedgeMode", "setSensexHedgeVal", "setSensexLockStep", "setSensexLockAmt",
      "setHedgeExitGap", "setSimFallback", "setOverrideIndex",
    ];
    let saveTimer = null;
    const pushSettings = () => {
      clearTimeout(saveTimer);
      saveTimer = setTimeout(async () => {
        try {
          const payload = {
            trade_mode: $("setTradeMode").value,
            strategy_indices: $("setStrategyIndex").value,
            product_type: $("setProductType").value,
            exit_order_type: $("setExitOrderType").value,
            entry_limit_buffer_pct: Number($("setBuyLimitBufPct").value),
            entry_limit_min_buffer_pts: Number($("setBuyLimitMinPts").value),
            sl_order_type: $("setSlOrderType").value,
            sl_limit_buffer_pct: Number($("setSlLimitBufPct").value),
            nifty_lots: Number($("setNiftyLots").value),
            sensex_lots: Number($("setSensexLots").value),
            nifty_hedge_mode: $("setNiftyHedgeMode").value,
            nifty_hedge_value: Number($("setNiftyHedgeVal").value),
            sensex_hedge_mode: $("setSensexHedgeMode").value,
            sensex_hedge_value: Number($("setSensexHedgeVal").value),
            sensex_lock_step: Number($("setSensexLockStep").value),
            sensex_lock_amount: Number($("setSensexLockAmt").value),
            square_off_hedge_delay_sec: Number($("setHedgeExitGap").value),
            simulated_market_fallback: $("setSimFallback").checked,
            override_active_index: $("setOverrideIndex").value,
          };
          const res = await api("/api/settings", { method: "POST", body: JSON.stringify(payload) });
          state.snapshot = res.snapshot;
          syncHeaderAndSidebar(res.snapshot);
          renderActiveTab();
        } catch (err) {
          toast(`Settings error: ${err.message}`, "err");
        }
      }, 150);
    };
    settingIds.forEach((id) => $(id)?.addEventListener("change", pushSettings));

    // Kotak Login / Logout
    $("btnLogin")?.addEventListener("click", async () => {
      const btn = $("btnLogin");
      if (btn) btn.disabled = true;
      $("loginFeedback").textContent = "Connecting to Kotak Neo...";
      try {
        const res = await api("/api/login", {
          timeoutMs: 25000,
          method: "POST",
          body: JSON.stringify({
            consumer_key: $("loginConsumerKey").value,
            mobile_number: $("loginMobile").value,
            ucc: $("loginUcc").value,
            mpin: $("loginMpin").value,
            totp_code: $("loginTotpCode").value,
            totp_secret: $("loginTotpSecret").value,
            environment: $("loginEnv").value,
          }),
        });
        $("loginFeedback").textContent = res.message || (res.ok ? "Connected!" : "Failed");
        if (res.ok) {
          const badge = $("kotakStatusBadge");
          if (badge) {
            badge.className = "badge badge-run";
            badge.textContent = "Connected";
          }
          if ($("kotakConnectedBox")) $("kotakConnectedBox").style.display = "flex";
          if ($("kotakConnectedText")) {
            $("kotakConnectedText").textContent = `UCC: ${res.kotak_ucc || "—"} | Login: ${res.last_login_time || "—"}`;
          }
          fetchSnapshot(true).catch(() => {});
        } else if (res.snapshot) {
          state.snapshot = res.snapshot;
          syncHeaderAndSidebar(res.snapshot);
        }
        toast(res.ok ? "Kotak Neo connected" : (res.message || "Login failed"), res.ok ? "ok" : "err");
      } catch (err) {
        $("loginFeedback").textContent = err.message;
        toast(`Kotak login error: ${err.message}`, "err");
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    $("btnLogout")?.addEventListener("click", async () => {
      const res = await api("/api/logout", { method: "POST", body: "{}" });
      state.snapshot = res.snapshot;
      syncHeaderAndSidebar(res.snapshot);
      renderActiveTab();
      toast("Logged out of Kotak Neo", "info");
    });

    $("btnReloadEnv")?.addEventListener("click", async () => {
      try {
        const env = await loadEnvCredentials(true);
        const loadedCount = ["consumer_key", "mobile_number", "ucc", "mpin", "totp_secret"].filter(
          (k) => Boolean(env[k])
        ).length;
        toast(`Loaded ${loadedCount}/5 Kotak fields from .env`, "ok");
      } catch (err) {
        toast(`Load .env failed: ${err.message}`, "err");
      }
    });

    // Engine actions
    const engineAction = async (action, label, timeoutMs = 25000) => {
      try {
        const res = await api("/api/engine", {
          method: "POST",
          timeoutMs,
          body: JSON.stringify({ action }),
        });
        state.snapshot = res.snapshot;
        syncHeaderAndSidebar(res.snapshot);
        renderActiveTab();
        if (label) toast(label, "ok");
      } catch (err) {
        toast(err.message, "err");
      }
    };

    $("btnStartMain")?.addEventListener("click", () => engineAction("start", "Strategy engine started"));
    $("btnStartSide")?.addEventListener("click", () => engineAction("start", "Strategy engine started"));
    $("btnStopMain")?.addEventListener("click", () => engineAction("stop", "Strategy engine paused"));
    $("btnStopSide")?.addEventListener("click", () => engineAction("stop", "Strategy engine paused"));
    $("btnTickMain")?.addEventListener("click", () => engineAction("tick", "Cycle ticked"));
    $("btnTickSide")?.addEventListener("click", () => engineAction("tick", "Cycle ticked"));
    $("btnSquareOff")?.addEventListener("click", async () => {
      const btn = $("btnSquareOff");
      if (btn) btn.disabled = true;
      const gapSec = Number($("setHedgeExitGap")?.value ?? 5);
      const waitMs = Math.max(45000, (gapSec + 30) * 1000);
      toast(`Squaring off short legs first, then hedges after ${gapSec}s gap...`, "info");
      try {
        await engineAction("square_off", "All positions squared off (shorts -> hedges)", waitMs);
      } finally {
        if (btn) btn.disabled = false;
      }
    });
    $("btnResetDay")?.addEventListener("click", () => engineAction("reset", "Day state reset"));
    $("btnClearCache")?.addEventListener("click", async () => {
      const btn = $("btnClearCache");
      if (btn) btn.disabled = true;
      try {
        const res = await api("/api/cache/clear", { method: "POST", body: "{}" });
        if (res.snapshot) {
          state.snapshot = res.snapshot;
          syncHeaderAndSidebar(res.snapshot);
        }
        toast(`Cleared ${res.deleted_files || 0} past cache file(s) (${Number(res.freed_mb || 0).toFixed(1)} MB freed, kept today's)`, "ok");
      } catch (err) {
        toast(`Clear cache failed: ${err.message}`, "err");
      } finally {
        if (btn && state.snapshot) btn.disabled = !!state.snapshot.running;
      }
    });
    $("btnRefreshIpFunds")?.addEventListener("click", () => engineAction("refresh_ip_funds", "Refreshed IP & Kotak Funds"));
    $("btnBacktestQuick")?.addEventListener("click", () => runBacktestAction(true));

    $("autoRefreshToggle")?.addEventListener("change", startAutoPoll);
  }

  // Boot: load .env credentials immediately (lock-free), then snapshot + live poll
  initListeners();
  switchTab(state.activeTab);
  loadEnvCredentials(false).catch(() => {});
  fetchSnapshot(false).finally(() => {
    fetchSnapshot(true).finally(() => startAutoPoll());
  });
})();

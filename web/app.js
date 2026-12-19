(() => {
  "use strict";

  const state = {
    range: "24h",
    chartMode: "power",
    overview: null,
    timeseries: null,
    analytics: null,
    sseConnected: false,
    mainHoverIdx: null,
    hourlyHoverIdx: null,
    refreshTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  // ---------- Formatters ----------
  const fmtNum = (val, digits = 2) =>
    val === null || val === undefined || Number.isNaN(Number(val))
      ? "—"
      : Number(val).toFixed(digits);

  const fmtTime = (iso, withDate = false) => {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    const opts = withDate
      ? { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false }
      : { hour: "2-digit", minute: "2-digit", hour12: false };
    return d.toLocaleString(undefined, opts);
  };

  const fmtAgo = (seconds) => {
    if (seconds === null || seconds === undefined) return "—";
    if (seconds < 60) return `${Math.max(0, Math.round(seconds))}s ago`;
    const mins = Math.round(seconds / 60);
    if (mins < 60) return `${mins}m ago`;
    const hrs = (mins / 60).toFixed(1);
    return `${hrs}h ago`;
  };

  // ---------- API ----------
  async function fetchJson(url, opts = {}) {
    const res = await fetch(url, { cache: "no-store", ...opts });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  async function refreshAll() {
    try {
      const [overview, timeseries, analytics] = await Promise.all([
        fetchJson("/api/overview"),
        fetchJson(`/api/timeseries?range=${encodeURIComponent(state.range)}`),
        fetchJson(`/api/analytics?range=${encodeURIComponent(state.range)}`),
      ]);
      state.overview = overview;
      state.timeseries = timeseries;
      state.analytics = analytics;
      renderAll();
    } catch (err) {
      showBanner(`Unable to fetch telemetry: ${err.message}`, true);
    }
  }

  function showBanner(msg, isWarn = false) {
    const el = $("status-banner");
    if (!msg) {
      el.classList.add("hidden");
      return;
    }
    el.textContent = msg;
    el.className = `banner${isWarn ? " warn" : ""}`;
  }

  // ---------- SSE Live Stream ----------
  function connectSSE() {
    const es = new EventSource("/api/stream");
    es.addEventListener("hello", () => {
      state.sseConnected = true;
      updateLivePill();
    });
    es.addEventListener("update", () => {
      refreshAll();
    });
    es.addEventListener("status", (ev) => {
      try {
        const data = JSON.parse(ev.data);
        if (data.backfilling) {
          showBanner(data.backfill_status || "Backfilling historical samples...", false);
        }
      } catch (_) {}
      refreshAll();
    });
    es.onerror = () => {
      state.sseConnected = false;
      updateLivePill();
    };
  }

  function updateLivePill() {
    const dot = $("live-dot");
    const label = $("live-label");
    const col = state.overview?.collector;
    const lag = state.overview?.live?.cloud_lag_s;

    if (!state.sseConnected) {
      dot.className = "dot warn";
      label.textContent = "Reconnecting…";
      return;
    }
    if (col && !col.online_mode) {
      dot.className = "dot warn";
      label.textContent = "Offline DB";
      return;
    }
    if (col?.last_poll_ok === false) {
      dot.className = "dot err";
      label.textContent = "Poll error";
      return;
    }
    dot.className = "dot live";
    label.textContent = lag !== null && lag !== undefined ? `LIVE · Zen ${fmtAgo(lag)}` : "LIVE";
  }

  // ---------- Rendering ----------
  function renderAll() {
    renderOverview();
    renderAnalytics();
    drawMainChart();
    drawHourlyChart();
    updateLivePill();
  }

  function renderOverview() {
    const ov = state.overview;
    if (!ov) return;

    const { site, live, storage, collector } = ov;
    const mainFuse = Number(site.main_fuse_a || 16);

    $("device-meta").textContent = [
      site.meter_id ? `Zen Meter ${site.meter_id}` : null,
      site.charger_id ? `${site.product_name || "Edge"} ${site.charger_id}` : null,
      `${mainFuse}A 3-Phase · ${site.tz_id || "UTC"}`,
    ].filter(Boolean).join("  ·  ");

    if (collector.backfilling) {
      showBanner(collector.backfill_status || "Backfilling historical power data...", false);
    } else if (collector.last_error) {
      showBanner(`Last cloud poll failed: ${collector.last_error}`, true);
    } else if (!collector.online_mode) {
      showBanner("Running in offline mode using local SQLite data.", false);
    } else {
      showBanner(null);
    }

    $("btn-backfill").disabled = Boolean(collector.backfilling || !collector.online_mode);
    $("btn-backfill").textContent = collector.backfilling ? "Backfilling…" : "Backfill 7D";

    // Hero power
    $("kpi-total-kw").textContent = live.zen ? fmtNum(live.total_kw, 2) : "—";
    $("kpi-house-kw").textContent = live.zen ? `${fmtNum(live.house_kw, 2)} kW` : "—";
    $("kpi-ev-kw").textContent = live.charger ? `${fmtNum(live.ev_kw, 2)} kW` : "—";
    $("kpi-sample-time").textContent = live.zen ? fmtTime(live.zen.timestamp) : "—";

    const deltaBadge = $("delta-badge");
    if (live.zen && live.avg_24h_kw) {
      const diff = live.total_kw - live.avg_24h_kw;
      const sign = diff >= 0 ? "+" : "";
      deltaBadge.textContent = `${sign}${diff.toFixed(2)} kW vs 24h avg`;
      deltaBadge.className = `badge ${diff > 1.0 ? "warn" : diff < -0.3 ? "good" : "info"}`;
    } else {
      deltaBadge.textContent = "Live";
      deltaBadge.className = "badge info";
    }

    // 3-Phase bars
    $("fuse-label").textContent = `${mainFuse} A main fuse`;
    const currents = live.zen ? [live.zen.l1_a, live.zen.l2_a, live.zen.l3_a] : [0, 0, 0];
    const voltages = live.charger ? [live.charger.v1, live.charger.v2, live.charger.v3] : [null, null, null];

    [0, 1, 2].forEach((i) => {
      const idx = i + 1;
      const amps = Number(currents[i] || 0);
      const pct = Math.min(100, (amps / mainFuse) * 100);
      const fill = $(`bar-l${idx}`);
      fill.style.width = `${pct.toFixed(1)}%`;
      fill.className = `bar-fill p${idx}${pct >= 80 ? " hot" : ""}`;
      $(`val-l${idx}`).textContent = live.zen ? `${amps.toFixed(1)} A` : "—";
      $(`volt-l${idx}`).textContent = voltages[i] ? `${Math.round(voltages[i])} V` : "";
    });

    // EV Charger
    $("charger-name").textContent = site.product_name || "EV Charger";
    const ch = live.charger;
    const chBadge = $("charger-state-badge");
    if (ch) {
      $("kpi-charger-kw").textContent = fmtNum(ch.power_kw, 2);
      $("kpi-session-kwh").textContent = `${fmtNum(ch.session_kwh, 2)} kWh`;
      $("kpi-lifetime-kwh").textContent = `${Math.round(ch.lifetime_kwh).toLocaleString()} kWh`;
      $("kpi-charger-limit").textContent = `${Math.round(ch.current_limit_a)} / ${Math.round(ch.circuit_fuse_a)} A`;
      chBadge.textContent = ch.state_label;
      chBadge.className = `badge ${
        ch.charging_state === 2 ? "good" : ch.charging_state === 4 ? "danger" : "info"
      }`;
    } else {
      $("kpi-charger-kw").textContent = "—";
      chBadge.textContent = "No data";
      chBadge.className = "badge";
    }

    // Storage badge & footer
    $("storage-badge").textContent = `${storage.zen_count.toLocaleString()} Zen samples stored`;
    const spanTxt = storage.zen_oldest_epoch && storage.zen_newest_epoch
      ? `History: ${fmtTime(new Date(storage.zen_oldest_epoch * 1000).toISOString(), true)} → ${fmtTime(new Date(storage.zen_newest_epoch * 1000).toISOString(), true)}`
      : "Waiting for samples";
    $("footer-status").textContent = `${spanTxt} · Poll every ${collector.poll_interval_s}s`;
  }

  function renderAnalytics() {
    const an = state.analytics;
    if (!an) return;

    $("window-span").textContent = `${state.range.toUpperCase()} · ${an.sample_count} pts`;
    $("kpi-window-kwh").textContent = fmtNum(an.energy_kwh, 2);
    $("kpi-baseload-kw").textContent = `${fmtNum(an.baseload_kw, 2)} kW`;
    $("kpi-avg-kw").textContent = `${fmtNum(an.avg_kw, 2)} kW`;
    $("kpi-peak-kw").textContent = `${fmtNum(an.peak_kw, 2)} kW`;
    $("kpi-peak-kw").title = an.peak_timestamp ? `Peak at ${fmtTime(an.peak_timestamp, true)}` : "";

    $("hourly-sub").textContent = `Average & peak kW by hour of day (${an.tz_id || "local"})`;

    // Insights
    const insightsEl = $("insights-list");
    insightsEl.innerHTML = "";
    (an.insights || []).forEach((ins) => {
      const div = document.createElement("div");
      div.className = `insight ${ins.severity || "info"}`;
      div.innerHTML = `
        <div class="insight-title">${escapeHtml(ins.title)}</div>
        <div class="insight-detail">${escapeHtml(ins.detail)}</div>
      `;
      insightsEl.appendChild(div);
    });

    // Phase balance
    const pa = an.phase_analysis;
    const tbody = $("phase-table-body");
    tbody.innerHTML = "";
    if (pa) {
      const imbBadge = $("imbalance-badge");
      imbBadge.textContent = `Imbalance ${pa.imbalance_score.toFixed(0)}/100`;
      imbBadge.className = `badge ${pa.imbalance_score >= 45 ? "warn" : pa.imbalance_score >= 25 ? "info" : "good"}`;

      pa.phases.forEach((p, idx) => {
        $(`share-l${idx + 1}`).style.width = `${p.share_pct}%`;
        const tr = document.createElement("tr");
        const hotClass = p.peak_fuse_pct >= 80 ? "text-rose" : p.peak_fuse_pct >= 60 ? "text-amber" : "";
        tr.innerHTML = `
          <td><span class="phase-tag p${idx + 1}">${p.name}</span></td>
          <td>${p.share_pct.toFixed(1)}%</td>
          <td>${p.avg_a.toFixed(1)} A</td>
          <td>${p.p95_a.toFixed(1)} A</td>
          <td class="${hotClass}"><strong>${p.peak_a.toFixed(1)} A</strong> <span class="muted">(${p.peak_fuse_pct.toFixed(0)}%)</span></td>
          <td>${p.headroom_a.toFixed(1)} A</td>
        `;
        tbody.appendChild(tr);
      });
    }

    // Load signatures
    const sigEl = $("signatures-container");
    sigEl.innerHTML = "";
    const sigs = an.load_signatures || [];
    $("events-count").textContent = `${(an.recent_events || []).length} recent transitions`;
    if (!sigs.length) {
      sigEl.innerHTML = `<div class="empty-note">No repeating step-changes ≥ 0.35 kW detected in this window yet. Try Backfill 7D or switch to 24H.</div>`;
    } else {
      sigs.forEach((s) => {
        const card = document.createElement("div");
        card.className = "sig-card";
        const metaParts = [
          `${s.occurrences}× seen`,
          s.avg_duration_min ? `~${s.avg_duration_min} min on` : null,
          s.avg_cycle_min ? `every ~${s.avg_cycle_min} min` : null,
          `last ${fmtTime(s.last_seen, state.range === "7d")}`,
        ].filter(Boolean);

        card.innerHTML = `
          <div class="sig-top">
            <strong>+${s.avg_delta_kw.toFixed(2)} kW on ${escapeHtml(s.phase)}</strong>
            <span class="badge info">${s.occurrences}×</span>
          </div>
          <div class="sig-meta">${metaParts.map((m) => `<span>${escapeHtml(m)}</span>`).join(" · ")}</div>
          <div class="muted small">${escapeHtml(s.hint)}</div>
        `;
        sigEl.appendChild(card);
      });
    }

    // Recent events table
    const evBody = $("events-table-body");
    evBody.innerHTML = "";
    const evs = an.recent_events || [];
    if (!evs.length) {
      evBody.innerHTML = `<tr><td colspan="6" class="empty-note">No step transitions ≥ 0.35 kW recorded in this window.</td></tr>`;
    } else {
      evs.slice(0, 15).forEach((ev) => {
        const isOn = ev.direction === "on";
        const sign = ev.delta_kw >= 0 ? "+" : "";
        const tr = document.createElement("tr");
        tr.innerHTML = `
          <td>${fmtTime(ev.timestamp, state.range === "7d")}</td>
          <td><span class="badge ${isOn ? "warn" : "good"}">${isOn ? "LOAD ON" : "LOAD OFF"}</span></td>
          <td><strong>${escapeHtml(ev.phase)}</strong></td>
          <td class="${isOn ? "text-amber" : "text-emerald"}"><strong>${sign}${ev.delta_kw.toFixed(2)} kW</strong></td>
          <td>${ev.from_kw.toFixed(2)} → ${ev.to_kw.toFixed(2)} kW</td>
          <td class="muted">${ev.delta_amps.l1 >= 0 ? "+" : ""}${ev.delta_amps.l1} / ${ev.delta_amps.l2 >= 0 ? "+" : ""}${ev.delta_amps.l2} / ${ev.delta_amps.l3 >= 0 ? "+" : ""}${ev.delta_amps.l3} A</td>
        `;
        evBody.appendChild(tr);
      });
    }
  }

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // ---------- High-DPI Canvas Helpers ----------
  function setupCanvas(canvas) {
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(100, Math.floor(rect.width));
    const h = Math.max(100, Math.floor(rect.height));
    if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
      canvas.width = Math.floor(w * dpr);
      canvas.height = Math.floor(h * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    return { ctx, w, h };
  }

  // ---------- Main Time-Series Chart ----------
  function drawMainChart() {
    const canvas = $("main-chart");
    const { ctx, w, h } = setupCanvas(canvas);
    const pts = state.timeseries?.points || [];
    const legendEl = $("main-legend");

    if (state.chartMode === "power") {
      $("main-chart-title").textContent = "Power Consumption Timeline";
      legendEl.innerHTML = `
        <span class="leg-item"><i class="sw cyan"></i>Total kW</span>
        <span class="leg-item"><i class="sw emerald"></i>EV Charger</span>
        <span class="leg-item"><i class="sw dashed"></i>Baseload</span>
      `;
    } else {
      $("main-chart-title").textContent = "3-Phase Current Timeline";
      legendEl.innerHTML = `
        <span class="leg-item"><i class="sw cyan"></i>L1</span>
        <span class="leg-item"><i class="sw amber"></i>L2</span>
        <span class="leg-item"><i class="sw violet"></i>L3</span>
        <span class="leg-item"><i class="sw rose"></i>Main Fuse</span>
      `;
    }

    if (pts.length < 2) {
      ctx.fillStyle = "#94a3b8";
      ctx.font = "13px -apple-system, BlinkMacSystemFont, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("Waiting for at least 2 telemetry samples…", w / 2, h / 2);
      return;
    }

    const pad = { top: 18, right: 18, bottom: 32, left: 48 };
    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;

    const minTs = pts[0].ts_epoch;
    const maxTs = pts[pts.length - 1].ts_epoch;
    const tsSpan = Math.max(1, maxTs - minTs);

    const mainFuse = Number(state.overview?.site?.main_fuse_a || 16);
    let maxY = 1;
    if (state.chartMode === "power") {
      const peak = Math.max(...pts.map((p) => Math.max(p.power_kw, p.peak_kw || 0)));
      maxY = Math.max(1.5, Math.ceil((peak * 1.18) * 2) / 2);
    } else {
      const peakA = Math.max(...pts.map((p) => Math.max(p.l1_a, p.l2_a, p.l3_a)));
      maxY = Math.max(mainFuse + 2, Math.ceil(peakA * 1.15));
    }

    const xOf = (ts) => pad.left + ((ts - minTs) / tsSpan) * plotW;
    const yOf = (val) => pad.top + plotH - (Math.max(0, val) / maxY) * plotH;

    // Horizontal gridlines & Y labels
    const ySteps = 4;
    ctx.strokeStyle = "rgba(148, 163, 184, 0.12)";
    ctx.lineWidth = 1;
    ctx.fillStyle = "#64748b";
    ctx.font = "11px -apple-system, BlinkMacSystemFont, sans-serif";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";

    for (let i = 0; i <= ySteps; i++) {
      const val = (maxY / ySteps) * i;
      const y = yOf(val);
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      const unit = state.chartMode === "power" ? "kW" : "A";
      ctx.fillText(`${val.toFixed(val < 10 && state.chartMode === "power" ? 1 : 0)} ${unit}`, pad.left - 8, y);
    }

    // X axis labels
    const xTicks = Math.min(6, Math.max(3, Math.floor(plotW / 140)));
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    for (let i = 0; i <= xTicks; i++) {
      const ts = minTs + (tsSpan * i) / xTicks;
      const x = xOf(ts);
      const label = fmtTime(new Date(ts * 1000).toISOString(), state.range === "7d");
      ctx.fillText(label, x, h - pad.bottom + 10);
    }

    if (state.chartMode === "power") {
      // Baseload dashed reference line
      const baseload = state.analytics?.baseload_kw;
      if (baseload && baseload > 0) {
        const by = yOf(baseload);
        ctx.save();
        ctx.strokeStyle = "rgba(148, 163, 184, 0.45)";
        ctx.setLineDash([5, 5]);
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.moveTo(pad.left, by);
        ctx.lineTo(w - pad.right, by);
        ctx.stroke();
        ctx.restore();
      }

      // Total power area gradient
      const grad = ctx.createLinearGradient(0, pad.top, 0, pad.top + plotH);
      grad.addColorStop(0, "rgba(56, 189, 248, 0.34)");
      grad.addColorStop(1, "rgba(56, 189, 248, 0.01)");

      ctx.beginPath();
      pts.forEach((p, idx) => {
        const x = xOf(p.ts_epoch);
        const y = yOf(p.power_kw);
        if (idx === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.lineTo(xOf(pts[pts.length - 1].ts_epoch), pad.top + plotH);
      ctx.lineTo(xOf(pts[0].ts_epoch), pad.top + plotH);
      ctx.closePath();
      ctx.fillStyle = grad;
      ctx.fill();

      // Total power line
      ctx.beginPath();
      pts.forEach((p, idx) => {
        const x = xOf(p.ts_epoch);
        const y = yOf(p.power_kw);
        if (idx === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.strokeStyle = "#38bdf8";
      ctx.lineWidth = 2.1;
      ctx.stroke();

      // EV Charger overlay if any non-zero charging occurred
      const hasEv = pts.some((p) => p.charger_kw > 0.05);
      if (hasEv) {
        ctx.beginPath();
        pts.forEach((p, idx) => {
          const x = xOf(p.ts_epoch);
          const y = yOf(p.charger_kw);
          if (idx === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.strokeStyle = "#34d399";
        ctx.lineWidth = 1.8;
        ctx.stroke();
      }
    } else {
      // Main fuse ceiling line
      const fy = yOf(mainFuse);
      ctx.save();
      ctx.strokeStyle = "rgba(251, 113, 133, 0.75)";
      ctx.setLineDash([6, 4]);
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      ctx.moveTo(pad.left, fy);
      ctx.lineTo(w - pad.right, fy);
      ctx.stroke();
      ctx.fillStyle = "#fb7185";
      ctx.textAlign = "left";
      ctx.textBaseline = "bottom";
      ctx.fillText(`${mainFuse} A fuse limit`, pad.left + 6, fy - 4);
      ctx.restore();

      const lines = [
        { key: "l1_a", color: "#38bdf8" },
        { key: "l2_a", color: "#f59e0b" },
        { key: "l3_a", color: "#a78bfa" },
      ];
      lines.forEach(({ key, color }) => {
        ctx.beginPath();
        pts.forEach((p, idx) => {
          const x = xOf(p.ts_epoch);
          const y = yOf(p[key]);
          if (idx === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.strokeStyle = color;
        ctx.lineWidth = 2;
        ctx.stroke();
      });
    }

    // Hover crosshair
    if (state.mainHoverIdx !== null && pts[state.mainHoverIdx]) {
      const p = pts[state.mainHoverIdx];
      const hx = xOf(p.ts_epoch);
      ctx.save();
      ctx.strokeStyle = "rgba(241, 245, 249, 0.3)";
      ctx.setLineDash([3, 3]);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(hx, pad.top);
      ctx.lineTo(hx, pad.top + plotH);
      ctx.stroke();
      ctx.restore();

      const dotY =
        state.chartMode === "power"
          ? yOf(p.power_kw)
          : yOf(Math.max(p.l1_a, p.l2_a, p.l3_a));
      ctx.beginPath();
      ctx.arc(hx, dotY, 4.5, 0, Math.PI * 2);
      ctx.fillStyle = state.chartMode === "power" ? "#38bdf8" : "#f1f5f9";
      ctx.fill();
      ctx.strokeStyle = "#090d16";
      ctx.lineWidth = 2;
      ctx.stroke();
    }

    // Store geometry for hover mapping
    canvas._geom = { pad, plotW, minTs, tsSpan, pts };
  }

  function handleMainHover(ev) {
    const canvas = $("main-chart");
    const tooltip = $("main-tooltip");
    const g = canvas._geom;
    if (!g || !g.pts.length) return;

    const rect = canvas.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    if (x < g.pad.left || x > rect.width - g.pad.right) {
      state.mainHoverIdx = null;
      tooltip.classList.add("hidden");
      drawMainChart();
      return;
    }

    const ratio = (x - g.pad.left) / g.plotW;
    const targetTs = g.minTs + ratio * g.tsSpan;
    let bestIdx = 0;
    let bestDiff = Infinity;
    for (let i = 0; i < g.pts.length; i++) {
      const diff = Math.abs(g.pts[i].ts_epoch - targetTs);
      if (diff < bestDiff) {
        bestDiff = diff;
        bestIdx = i;
      }
    }

    state.mainHoverIdx = bestIdx;
    drawMainChart();

    const p = g.pts[bestIdx];
    tooltip.innerHTML = `
      <div class="tt-title">${fmtTime(p.timestamp, true)}</div>
      <div class="tt-row"><span style="color:#38bdf8">Total Power</span><strong>${p.power_kw.toFixed(2)} kW</strong></div>
      <div class="tt-row"><span style="color:#94a3b8">House</span><strong>${p.house_kw.toFixed(2)} kW</strong></div>
      <div class="tt-row"><span style="color:#34d399">EV Charger</span><strong>${p.charger_kw.toFixed(2)} kW</strong></div>
      <div class="tt-row" style="margin-top:4px;padding-top:4px;border-top:1px solid #1f2b42">
        <span style="color:#38bdf8">L1 ${p.l1_a.toFixed(1)}A</span>
        <span style="color:#f59e0b">L2 ${p.l2_a.toFixed(1)}A</span>
        <span style="color:#a78bfa">L3 ${p.l3_a.toFixed(1)}A</span>
      </div>
    `;
    tooltip.classList.remove("hidden");

    const ttW = tooltip.offsetWidth || 180;
    const left = x + 16 + ttW > rect.width ? Math.max(8, x - ttW - 16) : x + 16;
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `14px`;
  }

  // ---------- 24-Hour Load Signature Chart ----------
  function drawHourlyChart() {
    const canvas = $("hourly-chart");
    const { ctx, w, h } = setupCanvas(canvas);
    const profile = state.analytics?.hourly_profile || [];
    const populated = profile.filter((b) => b.avg_kw !== null);

    if (!populated.length) {
      ctx.fillStyle = "#94a3b8";
      ctx.font = "13px -apple-system, BlinkMacSystemFont, sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("Not enough hourly data yet", w / 2, h / 2);
      return;
    }

    const pad = { top: 16, right: 12, bottom: 28, left: 42 };
    const plotW = w - pad.left - pad.right;
    const plotH = h - pad.top - pad.bottom;

    const maxPeak = Math.max(...populated.map((b) => b.peak_kw || b.avg_kw || 0));
    const maxY = Math.max(1.5, Math.ceil((maxPeak * 1.18) * 2) / 2);
    const yOf = (val) => pad.top + plotH - (Math.max(0, val) / maxY) * plotH;

    // Gridlines
    ctx.strokeStyle = "rgba(148, 163, 184, 0.11)";
    ctx.fillStyle = "#64748b";
    ctx.font = "11px -apple-system, BlinkMacSystemFont, sans-serif";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let i = 0; i <= 3; i++) {
      const val = (maxY / 3) * i;
      const y = yOf(val);
      ctx.beginPath();
      ctx.moveTo(pad.left, y);
      ctx.lineTo(w - pad.right, y);
      ctx.stroke();
      ctx.fillText(`${val.toFixed(1)}`, pad.left - 6, y);
    }

    const slotW = plotW / 24;
    const barW = Math.max(4, slotW * 0.62);

    profile.forEach((b, hIdx) => {
      const cx = pad.left + slotW * (hIdx + 0.5);
      const bx = cx - barW / 2;

      if (hIdx % 3 === 0) {
        ctx.fillStyle = "#64748b";
        ctx.textAlign = "center";
        ctx.textBaseline = "top";
        ctx.fillText(`${String(hIdx).padStart(2, "0")}`, cx, h - pad.bottom + 8);
      }

      if (b.avg_kw === null) return;

      const isHover = state.hourlyHoverIdx === hIdx;
      const avgY = yOf(b.avg_kw);
      const peakY = yOf(b.peak_kw);

      // Peak whisker
      ctx.strokeStyle = isHover ? "#fb7185" : "rgba(251, 113, 133, 0.55)";
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(cx, peakY);
      ctx.lineTo(cx, avgY);
      ctx.stroke();

      // Avg bar
      const barH = Math.max(2, pad.top + plotH - avgY);
      ctx.fillStyle = isHover ? "#7dd3fc" : "rgba(56, 189, 248, 0.72)";
      ctx.beginPath();
      ctx.roundRect(bx, avgY, barW, barH, [4, 4, 0, 0]);
      ctx.fill();

      // Peak cap dot
      ctx.beginPath();
      ctx.arc(cx, peakY, isHover ? 3.5 : 2.5, 0, Math.PI * 2);
      ctx.fillStyle = "#fb7185";
      ctx.fill();
    });

    canvas._geom = { pad, slotW, profile };
  }

  function handleHourlyHover(ev) {
    const canvas = $("hourly-chart");
    const tooltip = $("hourly-tooltip");
    const g = canvas._geom;
    if (!g) return;

    const rect = canvas.getBoundingClientRect();
    const x = ev.clientX - rect.left;
    const idx = Math.floor((x - g.pad.left) / g.slotW);
    if (idx < 0 || idx >= 24 || g.profile[idx]?.avg_kw === null) {
      state.hourlyHoverIdx = null;
      tooltip.classList.add("hidden");
      drawHourlyChart();
      return;
    }

    state.hourlyHoverIdx = idx;
    drawHourlyChart();

    const b = g.profile[idx];
    tooltip.innerHTML = `
      <div class="tt-title">Hour ${b.label} (${b.count} samples)</div>
      <div class="tt-row"><span style="color:#38bdf8">Average</span><strong>${b.avg_kw.toFixed(2)} kW</strong></div>
      <div class="tt-row"><span style="color:#fb7185">Peak</span><strong>${b.peak_kw.toFixed(2)} kW</strong></div>
      <div class="tt-row"><span style="color:#94a3b8">Minimum</span><strong>${b.min_kw.toFixed(2)} kW</strong></div>
    `;
    tooltip.classList.remove("hidden");
    const ttW = tooltip.offsetWidth || 165;
    const left = x + 14 + ttW > rect.width ? Math.max(8, x - ttW - 14) : x + 14;
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `12px`;
  }

  // ---------- Event Wiring ----------
  function initControls() {
    document.querySelectorAll("[data-range]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.range = btn.dataset.range;
        document.querySelectorAll("[data-range]").forEach((b) => b.classList.toggle("active", b === btn));
        refreshAll();
      });
    });

    document.querySelectorAll("[data-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.chartMode = btn.dataset.mode;
        document.querySelectorAll("[data-mode]").forEach((b) => b.classList.toggle("active", b === btn));
        drawMainChart();
      });
    });

    $("btn-poll").addEventListener("click", async () => {
      const btn = $("btn-poll");
      btn.disabled = true;
      btn.textContent = "Polling…";
      try {
        await fetchJson("/api/poll", { method: "POST" });
        await refreshAll();
      } catch (err) {
        showBanner(`Manual poll failed: ${err.message}`, true);
      } finally {
        btn.disabled = false;
        btn.textContent = "Refresh";
      }
    });

    $("btn-backfill").addEventListener("click", async () => {
      const btn = $("btn-backfill");
      btn.disabled = true;
      btn.textContent = "Starting…";
      try {
        await fetchJson("/api/backfill?hours=168", { method: "POST" });
        showBanner("Backfilling last 7 days of 1-minute samples into local SQLite…", false);
        await refreshAll();
      } catch (err) {
        showBanner(`Backfill failed: ${err.message}`, true);
      }
    });

    const mainCanvas = $("main-chart");
    mainCanvas.addEventListener("mousemove", handleMainHover);
    mainCanvas.addEventListener("mouseleave", () => {
      state.mainHoverIdx = null;
      $("main-tooltip").classList.add("hidden");
      drawMainChart();
    });

    const hourlyCanvas = $("hourly-chart");
    hourlyCanvas.addEventListener("mousemove", handleHourlyHover);
    hourlyCanvas.addEventListener("mouseleave", () => {
      state.hourlyHoverIdx = null;
      $("hourly-tooltip").classList.add("hidden");
      drawHourlyChart();
    });

    window.addEventListener("resize", () => {
      drawMainChart();
      drawHourlyChart();
    });
  }

  // ---------- Boot ----------
  initControls();
  connectSSE();
  refreshAll();
  // Periodic fallback sync in addition to SSE
  state.refreshTimer = setInterval(refreshAll, 60000);
})();

(() => {
  const state = {
    data: null,
    chartMode: null,
    contextMode: "full",
  };

  const $ = (id) => document.getElementById(id);

  // ---------- Theme ----------
  function applyTheme(theme) {
    if (theme === "light") {
      document.documentElement.setAttribute("data-theme", "light");
      $("theme-icon").textContent = "☾";
    } else {
      document.documentElement.removeAttribute("data-theme");
      $("theme-icon").textContent = "☀";
    }
    localStorage.setItem("bwg-theme", theme);
  }

  applyTheme(localStorage.getItem("bwg-theme") || "dark");

  $("btn-theme").addEventListener("click", () => {
    const current = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
    applyTheme(current === "light" ? "dark" : "light");
  });

  // ---------- Toast ----------
  let toastTimer = null;
  function showToast(message, type = "ok") {
    const elNode = $("status-banner");
    elNode.textContent = message;
    elNode.className = `toast ${type}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => elNode.classList.add("hidden"), 5500);
  }

  // ---------- Helpers ----------
  function fmtNum(val, suffix = "") {
    if (val === null || val === undefined) return "—";
    const num = typeof val === "number" ? val.toLocaleString() : String(val);
    return `${num}${suffix}`;
  }

  function fmtSport(type) {
    if (!type) return "Activity";
    return type
      .replace(/_/g, " ")
      .replace(/\b\w/g, (c) => c.toUpperCase());
  }

  function fmtDuration(mins) {
    if (mins === null || mins === undefined) return "—";
    const total = Math.round(mins);
    const h = Math.floor(total / 60);
    const m = total % 60;
    return h > 0 ? `${h}h ${String(m).padStart(2, "0")}m` : `${m} min`;
  }

  function deviceSupports(data, capability) {
    const dev = data?.device;
    if (!dev || dev[capability] === null || dev[capability] === undefined) return true;
    return Boolean(dev[capability]);
  }

  function hasReadinessSupport(data) {
    return (
      deviceSupports(data, "training_readiness_capable") ||
      (data?.daily_metrics || []).some((m) => m.training_readiness != null)
    );
  }

  function hasAcuteLoadSupport(data) {
    return (
      deviceSupports(data, "acute_load_capable") ||
      (data?.daily_metrics || []).some((m) => m.acute_load != null)
    );
  }

  function hrvPillClass(status) {
    if (!status) return "pill";
    const s = status.toUpperCase();
    if (s === "BALANCED") return "pill pill-green";
    if (s === "UNBALANCED" || s === "LOW") return "pill pill-amber";
    if (s === "POOR") return "pill pill-rose";
    return "pill pill-accent";
  }

  function scoreColor(score) {
    if (score === null || score === undefined) return "var(--text-faint)";
    if (score >= 75) return "var(--green)";
    if (score >= 50) return "var(--accent)";
    if (score >= 25) return "var(--amber)";
    return "var(--rose)";
  }

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "style") node.setAttribute("style", v);
      else node.setAttribute(k, v);
    }
    for (const child of children) {
      if (typeof child === "string") node.appendChild(document.createTextNode(child));
      else if (child) node.appendChild(child);
    }
    return node;
  }

  function svgEl(tag, attrs = {}) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attrs)) {
      node.setAttribute(k, String(v));
    }
    return node;
  }

  // ---------- Safe Markdown renderer ----------
  function appendInlineMarkdown(parent, text) {
    const tokenRe = /(\*\*[^*]+\*\*|`[^`]+`|\*[^*]+\*)/g;
    let last = 0;
    let match;
    while ((match = tokenRe.exec(text)) !== null) {
      if (match.index > last) {
        parent.appendChild(document.createTextNode(text.slice(last, match.index)));
      }
      const tok = match[0];
      if (tok.startsWith("**")) {
        parent.appendChild(el("strong", { text: tok.slice(2, -2) }));
      } else if (tok.startsWith("`")) {
        parent.appendChild(el("code", { text: tok.slice(1, -1) }));
      } else if (tok.startsWith("*")) {
        parent.appendChild(el("em", { text: tok.slice(1, -1) }));
      }
      last = tokenRe.lastIndex;
    }
    if (last < text.length) {
      parent.appendChild(document.createTextNode(text.slice(last)));
    }
  }

  function renderMarkdown(container, markdown) {
    container.replaceChildren();
    const lines = (markdown || "").replace(/\r\n/g, "\n").split("\n");
    let ul = null;

    const flushList = () => {
      if (ul) {
        container.appendChild(ul);
        ul = null;
      }
    };

    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line) {
        flushList();
        continue;
      }
      if (/^[-*•]\s+/.test(line)) {
        if (!ul) ul = el("ul");
        const li = el("li");
        appendInlineMarkdown(li, line.replace(/^[-*•]\s+/, ""));
        ul.appendChild(li);
        continue;
      }
      flushList();
      if (/^#{1,4}\s+/.test(line)) {
        const h = el("h4");
        appendInlineMarkdown(h, line.replace(/^#{1,4}\s+/, ""));
        container.appendChild(h);
      } else {
        const p = el("p");
        appendInlineMarkdown(p, line);
        container.appendChild(p);
      }
    }
    flushList();
  }

  // ---------- Render Hero (adapts generically to watch capabilities) ----------
  function renderHero(data) {
    const m = data.latest_metrics;
    const eff = data.effective_date;
    const today = data.today;
    const deviceName = data.device?.display_name || "Garmin Watch";

    $("hero-device-pill").textContent = deviceName;

    if (!eff || !m) {
      $("date-subtitle").textContent = `${deviceName} · No metrics synced yet — click Sync Garmin`;
      $("hero-readiness").textContent = "—";
      $("hero-ring-label").textContent = "Recovery";
      $("hero-date-pill").textContent = "No data";
      $("hero-hrv-pill").textContent = "HRV: —";
      $("hero-feedback").textContent = "Run Sync Garmin to populate your dashboard";
      $("hero-meta").textContent = "Local SQLite database is currently empty.";
      return;
    }

    const isFallback = eff !== today;
    $("date-subtitle").textContent = isFallback
      ? `${deviceName} · Latest synced day (${eff} — ${today} not synced yet)`
      : `${deviceName} · Metrics for today (${eff})`;

    $("hero-date-pill").textContent = isFallback ? `${eff} (latest)` : `${eff} (today)`;
    $("hero-hrv-pill").className = hrvPillClass(m.hrv_status);
    if (m.hrv_last_night_avg != null) {
      const statusSuffix = m.hrv_status && m.hrv_status !== "NONE" ? ` (${m.hrv_status})` : "";
      $("hero-hrv-pill").textContent = `HRV: ${m.hrv_last_night_avg} ms${statusSuffix}`;
    } else {
      $("hero-hrv-pill").textContent = `HRV: ${m.hrv_status || "N/A"}`;
    }

    const useReadiness = hasReadinessSupport(data) && m.training_readiness != null;
    let gaugeScore = null;
    let gaugeLabel = "Readiness";
    let headline = m.dsw_prompt || "Daily recovery summary";

    if (useReadiness) {
      gaugeScore = m.training_readiness;
      gaugeLabel = "Readiness";
      headline = m.dsw_prompt || `Training Readiness ${m.training_readiness}/100`;
    } else if (m.sleep_score != null) {
      gaugeScore = m.sleep_score;
      gaugeLabel = "Sleep";
      const summaryParts = [];
      if (m.sleep_duration_mins != null) summaryParts.push(`${fmtDuration(m.sleep_duration_mins)} sleep`);
      if (m.hrv_last_night_avg != null) summaryParts.push(`HRV ${m.hrv_last_night_avg} ms`);
      if (m.body_battery_lowest != null && m.body_battery_highest != null) {
        summaryParts.push(`Body Battery ${m.body_battery_lowest}–${m.body_battery_highest}`);
      }
      if (m.vo2max_running != null) summaryParts.push(`VO2 Max ${m.vo2max_running}`);
      headline = summaryParts.length ? summaryParts.join(" · ") : `Sleep Score ${m.sleep_score}/100`;
    } else if (m.body_battery_highest != null) {
      gaugeScore = m.body_battery_highest;
      gaugeLabel = "Body Bat";
      headline = `Peak Body Battery ${m.body_battery_highest}/100`;
    }

    $("hero-readiness").textContent = gaugeScore != null ? String(gaugeScore) : "—";
    $("hero-ring-label").textContent = gaugeLabel;
    const circumference = 2 * Math.PI * 50;
    const pct = gaugeScore != null ? Math.max(0, Math.min(100, gaugeScore)) / 100 : 0;
    const arc = $("readiness-arc");
    arc.style.strokeDashoffset = String(circumference * (1 - pct));
    arc.style.stroke = scoreColor(gaugeScore);

    $("hero-feedback").textContent = headline;
    $("hero-meta").textContent = `${data.daily_metrics.length} days of metrics · ${data.activities.length} activities · updated ${data.generated_at}`;
  }

  // ---------- Render KPI Cards (capability-aware) ----------
  function renderKpis(data) {
    const grid = $("kpi-grid");
    grid.replaceChildren();
    const m = data.latest_metrics || {};

    const stepsPct = m.steps != null && m.steps_goal ? Math.min(100, Math.round((m.steps / m.steps_goal) * 100)) : null;
    const imPct = m.intensity_minutes_weekly != null && m.intensity_minutes_weekly_goal
      ? Math.min(100, Math.round((m.intensity_minutes_weekly / m.intensity_minutes_weekly_goal) * 100))
      : null;

    const sleepStages = [];
    if (m.sleep_deep_mins != null) sleepStages.push(`Deep ${fmtDuration(m.sleep_deep_mins)}`);
    if (m.sleep_rem_mins != null) sleepStages.push(`REM ${fmtDuration(m.sleep_rem_mins)}`);
    const sleepWindow = m.sleep_start_local && m.sleep_end_local ? `${m.sleep_start_local}–${m.sleep_end_local}` : "";
    const sleepSub = [sleepWindow, ...sleepStages].filter(Boolean).join(" · ") || "Not available";

    const hrPeakSub = m.hr_max != null
      ? `Range ${m.hr_min ?? "?"}–${m.hr_max} bpm${m.hr_max_time ? ` (peak ${m.hr_max_time})` : ""}`
      : "Daily resting baseline";

    const hrvSubParts = [];
    if (m.hrv_weekly_avg != null) hrvSubParts.push(`7d avg ${m.hrv_weekly_avg} ms`);
    if (m.hrv_status && m.hrv_status !== "NONE") hrvSubParts.push(m.hrv_status);
    else if (m.hrv_feedback) hrvSubParts.push(m.hrv_feedback.replace(/_/g, " ").toLowerCase());

    const bbVal = m.body_battery_lowest != null && m.body_battery_highest != null
      ? `${m.body_battery_lowest}–${m.body_battery_highest}`
      : m.body_battery_charged != null
        ? `+${m.body_battery_charged}`
        : "—";
    const bbUnit = m.body_battery_lowest != null && m.body_battery_highest != null
      ? ""
      : m.body_battery_drained != null
        ? `/ -${m.body_battery_drained}`
        : "";
    const bbSub = m.body_battery_charged != null || m.body_battery_drained != null
      ? `+${m.body_battery_charged ?? "?"} charged / -${m.body_battery_drained ?? "?"} drained`
      : "Daily energy range";

    const stressSub = m.stress_max != null
      ? `Peak ${m.stress_max}/100${m.stress_max_time ? ` at ${m.stress_max_time}` : ""}`
      : "0–100 all-day scale";

    const cards = [
      {
        label: "Sleep",
        value: m.sleep_duration_mins != null ? fmtDuration(m.sleep_duration_mins) : (m.sleep_score ?? "—"),
        unit: m.sleep_duration_mins != null && m.sleep_score != null ? `(${m.sleep_score}/100)` : "",
        sub: sleepSub,
        bar: m.sleep_score != null ? Math.min(100, m.sleep_score) : null,
        color: "var(--violet)",
      },
      {
        label: "Heart Rate",
        value: m.rhr ?? "—",
        unit: m.rhr != null ? "bpm RHR" : "",
        sub: hrPeakSub,
      },
      {
        label: "Overnight HRV",
        value: m.hrv_last_night_avg ?? (m.hrv_status || "—"),
        unit: m.hrv_last_night_avg != null ? "ms" : "",
        sub: hrvSubParts.join(" · ") || "Autonomic recovery balance",
      },
      {
        label: "Body Battery",
        value: bbVal,
        unit: bbUnit,
        sub: bbSub,
        bar: m.body_battery_highest != null ? Math.min(100, m.body_battery_highest) : null,
        color: "var(--accent)",
      },
      {
        label: "Stress Level",
        value: m.stress_avg ?? "—",
        unit: m.stress_avg != null ? "avg" : "",
        sub: stressSub,
        bar: m.stress_avg != null ? Math.min(100, m.stress_avg) : null,
        color: m.stress_avg > 50 ? "var(--amber)" : "var(--green)",
      },
      {
        label: "Steps",
        value: m.steps != null ? m.steps.toLocaleString() : "—",
        unit: "",
        sub: m.steps_goal ? `Goal: ${m.steps_goal.toLocaleString()} (${stepsPct ?? 0}%)` : "No step goal recorded",
        bar: stepsPct,
        color: "var(--accent)",
      },
      {
        label: "Intensity Minutes",
        value: m.intensity_minutes_weekly ?? "—",
        unit: m.intensity_minutes_weekly != null ? "min" : "",
        sub: m.intensity_minutes_weekly_goal
          ? `Weekly goal: ${m.intensity_minutes_weekly_goal} min (${imPct ?? 0}%)`
          : "Week-to-date total",
        bar: imPct,
        color: "var(--green)",
      },
    ];

    if (hasAcuteLoadSupport(data)) {
      cards.push({
        label: "Acute Training Load",
        value: m.acute_load != null ? Math.round(m.acute_load) : "—",
        unit: "",
        sub: m.vo2max_running != null ? `VO2 Max (Run): ${m.vo2max_running}` : "7-day rolling exercise load",
      });
    } else {
      const latestVo2 = m.vo2max_running ??
        [...(data.daily_metrics || [])].reverse().find((r) => r.vo2max_running != null)?.vo2max_running;
      cards.push({
        label: "Calories & Fitness",
        value: m.calories_total != null ? m.calories_total.toLocaleString() : (latestVo2 ?? "—"),
        unit: m.calories_total != null ? "kcal" : (latestVo2 != null ? "VO2 Max" : ""),
        sub: [
          m.calories_active != null ? `${m.calories_active.toLocaleString()} active kcal` : null,
          latestVo2 != null ? `VO2 Max ${latestVo2}` : null,
          m.floors_ascended != null ? `${m.floors_ascended} floors` : null,
        ].filter(Boolean).join(" · ") || "Daily energy expenditure",
      });
    }

    for (const c of cards) {
      const valueEl = el("div", { class: "kpi-value" }, [
        String(c.value),
        c.unit ? el("span", { class: "kpi-unit", text: c.unit }) : null,
      ]);
      const children = [
        el("div", { class: "kpi-label", text: c.label }),
        valueEl,
        el("div", { class: "kpi-sub", text: c.sub }),
      ];
      if (c.bar !== null && c.bar !== undefined) {
        children.push(
          el("div", { class: "progress-track" }, [
            el("div", {
              class: "progress-bar",
              style: `width: ${c.bar}%; background: ${c.color || "var(--accent)"};`,
            }),
          ])
        );
      }
      grid.appendChild(el("div", { class: "kpi-card" }, children));
    }
  }

  // ---------- Interactive SVG Chart (capability-aware tabs) ----------
  const ALL_CHART_CONFIGS = {
    readiness_sleep: {
      tab: "Readiness & Sleep",
      subtitle: "Training Readiness & Sleep Score (0–100)",
      type: "line",
      fixedMax: 100,
      series: [
        { key: "training_readiness", label: "Readiness", color: "#38bdf8" },
        { key: "sleep_score", label: "Sleep Score", color: "#a78bfa" },
      ],
    },
    sleep_bb: {
      tab: "Sleep & Body Battery",
      subtitle: "Sleep Score & Daily Peak Body Battery (0–100)",
      type: "line",
      fixedMax: 100,
      series: [
        { key: "sleep_score", label: "Sleep Score", color: "#a78bfa" },
        { key: "body_battery_highest", label: "Peak Body Battery", color: "#38bdf8" },
      ],
    },
    hrv_rhr: {
      tab: "HRV & RHR",
      subtitle: "Overnight HRV (ms) & Resting Heart Rate (bpm)",
      type: "line",
      series: [
        { key: "hrv_last_night_avg", label: "HRV (ms)", color: "#34d399" },
        { key: "rhr", label: "RHR (bpm)", color: "#fb7185" },
      ],
    },
    rhr_stress: {
      tab: "Stress & Peak HR",
      subtitle: "Average Stress (0–100) & Daily Peak Heart Rate (bpm)",
      type: "line",
      series: [
        { key: "stress_avg", label: "Avg Stress", color: "#fbbf24" },
        { key: "hr_max", label: "Peak HR (bpm)", color: "#fb7185" },
      ],
    },
    steps: {
      tab: "Steps",
      subtitle: "Daily Steps vs. Goal",
      type: "bar",
      series: [{ key: "steps", label: "Steps", color: "#34d399" }],
    },
    acute_load: {
      tab: "Acute Load",
      subtitle: "Acute Training Load",
      type: "line",
      series: [{ key: "acute_load", label: "Acute Load", color: "#38bdf8" }],
    },
  };

  function chartTabKeys(data) {
    const keys = hasReadinessSupport(data)
      ? ["readiness_sleep", "hrv_rhr", "rhr_stress", "steps"]
      : ["sleep_bb", "hrv_rhr", "rhr_stress", "steps"];
    if (hasAcuteLoadSupport(data)) keys.push("acute_load");
    return keys;
  }

  function renderChartTabs(data) {
    const tabsEl = $("chart-tabs");
    const keys = chartTabKeys(data);
    if (!state.chartMode || !keys.includes(state.chartMode)) {
      state.chartMode = keys[0];
    }
    tabsEl.replaceChildren();
    for (const k of keys) {
      const active = k === state.chartMode;
      tabsEl.appendChild(
        el("button", {
          type: "button",
          role: "tab",
          class: `seg-btn${active ? " active" : ""}`,
          "data-chart": k,
          "aria-selected": String(active),
          text: ALL_CHART_CONFIGS[k].tab,
        })
      );
    }
  }

  function renderChart(data) {
    renderChartTabs(data);
    const stage = $("chart-stage");
    const legend = $("chart-legend");
    stage.replaceChildren();
    legend.replaceChildren();

    const cfg = ALL_CHART_CONFIGS[state.chartMode];
    $("chart-sub").textContent = cfg.subtitle;

    const rows = data.daily_metrics || [];
    if (!rows.length) {
      stage.appendChild(el("p", { class: "empty-state", text: "No daily metrics synced yet." }));
      return;
    }

    const values = [];
    for (const r of rows) {
      for (const s of cfg.series) {
        if (r[s.key] != null) values.push(Number(r[s.key]));
      }
      if (state.chartMode === "steps" && r.steps_goal != null) {
        values.push(Number(r.steps_goal));
      }
    }

    if (!values.length) {
      stage.appendChild(el("p", { class: "empty-state", text: "No readings recorded for this metric yet." }));
      return;
    }

    const W = 680;
    const H = 240;
    const pad = { top: 16, right: 18, bottom: 32, left: 46 };
    const plotW = W - pad.left - pad.right;
    const plotH = H - pad.top - pad.bottom;

    const minVal = cfg.type === "bar" ? 0 : Math.max(0, Math.floor(Math.min(...values) * 0.85));
    const maxVal = cfg.fixedMax || Math.ceil(Math.max(...values) * 1.1) || 100;
    const span = Math.max(1, maxVal - minVal);

    const xAt = (i) =>
      rows.length === 1
        ? pad.left + plotW / 2
        : pad.left + (i / (rows.length - 1)) * plotW;
    const yAt = (v) => pad.top + plotH - ((v - minVal) / span) * plotH;

    const svg = svgEl("svg", {
      class: "chart-svg",
      viewBox: `0 0 ${W} ${H}`,
      role: "img",
      "aria-label": cfg.subtitle,
    });

    const ticks = 4;
    for (let t = 0; t <= ticks; t++) {
      const val = Math.round(minVal + (span * t) / ticks);
      const y = yAt(val);
      svg.appendChild(svgEl("line", { class: "chart-grid-line", x1: pad.left, x2: W - pad.right, y1: y, y2: y }));
      const label = svgEl("text", { class: "chart-axis-text", x: pad.left - 8, y: y + 4, "text-anchor": "end" });
      label.textContent = val >= 1000 ? `${(val / 1000).toFixed(1)}k` : String(val);
      svg.appendChild(label);
    }

    const step = Math.max(1, Math.ceil(rows.length / 6));
    rows.forEach((r, i) => {
      if (i % step === 0 || i === rows.length - 1) {
        const lbl = svgEl("text", {
          class: "chart-axis-text",
          x: xAt(i),
          y: H - 8,
          "text-anchor": i === 0 ? "start" : i === rows.length - 1 ? "end" : "middle",
        });
        lbl.textContent = r.date.slice(5);
        svg.appendChild(lbl);
      }
    });

    const tooltip = el("div", { class: "chart-tooltip hidden" });
    stage.appendChild(tooltip);

    const showTip = (evt, text) => {
      tooltip.textContent = text;
      tooltip.classList.remove("hidden");
      const rect = stage.getBoundingClientRect();
      const left = Math.min(rect.width - 190, Math.max(8, evt.clientX - rect.left + 12));
      const top = Math.max(8, evt.clientY - rect.top - 36);
      tooltip.style.left = `${left}px`;
      tooltip.style.top = `${top}px`;
    };
    const hideTip = () => tooltip.classList.add("hidden");

    if (cfg.type === "bar") {
      const s = cfg.series[0];
      const barSlot = plotW / Math.max(rows.length, 1);
      const barW = Math.min(36, Math.max(8, barSlot * 0.62));
      rows.forEach((r, i) => {
        const v = r[s.key];
        if (v == null) return;
        const cx = rows.length === 1 ? pad.left + plotW / 2 : pad.left + barSlot * i + barSlot / 2;
        const y = yAt(v);
        const h = Math.max(2, pad.top + plotH - y);
        const rect = svgEl("rect", {
          x: cx - barW / 2,
          y,
          width: barW,
          height: h,
          rx: 4,
          fill: s.color,
          opacity: "0.88",
        });
        rect.addEventListener("mousemove", (e) =>
          showTip(e, `${r.date}: ${Number(v).toLocaleString()} steps`)
        );
        rect.addEventListener("mouseleave", hideTip);
        svg.appendChild(rect);
      });

      const goalRow = [...rows].reverse().find((r) => r.steps_goal != null);
      if (goalRow) {
        const gy = yAt(goalRow.steps_goal);
        svg.appendChild(
          svgEl("line", {
            x1: pad.left,
            x2: W - pad.right,
            y1: gy,
            y2: gy,
            stroke: "#fbbf24",
            "stroke-width": 1.5,
            "stroke-dasharray": "5 5",
          })
        );
        legend.appendChild(
          el("span", { class: "legend-item" }, [
            el("span", { class: "legend-dot", style: "background: #fbbf24;" }),
            `Goal (${goalRow.steps_goal.toLocaleString()})`,
          ])
        );
      }
    } else {
      for (const s of cfg.series) {
        const pts = [];
        rows.forEach((r, i) => {
          if (r[s.key] != null) {
            pts.push({ x: xAt(i), y: yAt(Number(r[s.key])), date: r.date, val: Number(r[s.key]), row: r });
          }
        });
        if (pts.length > 1) {
          const d = pts.map((p, idx) => `${idx === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
          svg.appendChild(
            svgEl("path", {
              d,
              fill: "none",
              stroke: s.color,
              "stroke-width": 2.4,
              "stroke-linecap": "round",
              "stroke-linejoin": "round",
            })
          );
        }
        for (const p of pts) {
          const dot = svgEl("circle", {
            cx: p.x,
            cy: p.y,
            r: 4.2,
            fill: s.color,
            stroke: "var(--bg-card)",
            "stroke-width": 1.8,
          });
          dot.addEventListener("mousemove", (e) => {
            const extra = s.key === "hr_max" && p.row.hr_max_time ? ` @ ${p.row.hr_max_time}` : "";
            showTip(e, `${p.date} · ${s.label}: ${Math.round(p.val * 10) / 10}${extra}`);
          });
          dot.addEventListener("mouseleave", hideTip);
          svg.appendChild(dot);
        }
      }
    }

    for (const s of cfg.series) {
      legend.prepend(
        el("span", { class: "legend-item" }, [
          el("span", { class: "legend-dot", style: `background: ${s.color};` }),
          s.label,
        ])
      );
    }

    stage.prepend(svg);
  }

  // ---------- Render Activities ----------
  function makeTeCell(val, color) {
    if (val === null || val === undefined) {
      return el("td", { text: "—" });
    }
    const pct = Math.min(100, Math.round((Number(val) / 5) * 100));
    return el("td", {}, [
      el("div", { class: "te-bar-wrap" }, [
        el("div", { class: "te-track" }, [
          el("div", { class: "te-fill", style: `width: ${pct}%; background: ${color};` }),
        ]),
        el("span", { text: Number(val).toFixed(1) }),
      ]),
    ]);
  }

  function renderActivities(data) {
    const all = data.activities || [];
    const sportSelect = $("filter-sport");
    const prevSport = sportSelect.value;

    const types = [...new Set(all.map((a) => a.type).filter(Boolean))].sort();
    sportSelect.replaceChildren(el("option", { value: "", text: "All sports" }));
    for (const t of types) {
      sportSelect.appendChild(el("option", { value: t, text: fmtSport(t) }));
    }
    if (types.includes(prevSport)) sportSelect.value = prevSport;

    applyActivityFilter();
  }

  function applyActivityFilter() {
    const all = state.data?.activities || [];
    const sport = $("filter-sport").value;
    const query = $("filter-search").value.trim().toLowerCase();

    const filtered = all.filter((a) => {
      if (sport && a.type !== sport) return false;
      if (query) {
        const hay = `${a.date || ""} ${a.name || ""} ${a.type || ""} ${fmtSport(a.type)}`.toLowerCase();
        if (!hay.includes(query)) return false;
      }
      return true;
    });

    $("activities-sub").textContent = `${filtered.length} of ${all.length} logged sessions`;
    const tbody = $("activities-tbody");
    tbody.replaceChildren();

    if (!filtered.length) {
      tbody.appendChild(el("tr", {}, [el("td", { colspan: "8", class: "empty-cell", text: "No matching activities." })]));
      return;
    }

    for (const a of filtered) {
      const dateStr = a.start_time ? `${a.date} ${a.start_time}` : (a.date || "—");
      const hrStr = a.avg_hr != null
        ? `${a.avg_hr}${a.max_hr != null ? ` / ${a.max_hr}` : ""} bpm`
        : "—";
      const actCell = el("td", {}, [
        el("span", { class: "pill pill-accent", text: fmtSport(a.type) }),
        a.name && a.name.toLowerCase() !== fmtSport(a.type).toLowerCase()
          ? el("span", { style: "margin-left: 8px; font-weight: 550;", text: a.name })
          : null,
      ]);
      tbody.appendChild(
        el("tr", {}, [
          el("td", { text: dateStr }),
          actCell,
          el("td", { class: "num", text: a.distance_km ? `${a.distance_km} km` : "—" }),
          el("td", { class: "num", text: fmtDuration(a.duration_mins) }),
          el("td", { class: "num", text: hrStr }),
          el("td", { class: "num", text: a.calories != null ? `${a.calories} kcal` : "—" }),
          makeTeCell(a.aerobic_te, "var(--accent)"),
          makeTeCell(a.anaerobic_te, "var(--violet)"),
        ])
      );
    }
  }

  // ---------- Render Bottom Cards ----------
  function renderRacePredictions(data) {
    const container = $("race-predictions");
    container.replaceChildren();
    const rp = data.race_predictions;
    if (!rp) {
      $("race-pred-sub").textContent = "Not synced yet";
      container.appendChild(el("p", { class: "empty-state", text: "No race predictions available." }));
      return;
    }

    $("race-pred-sub").textContent = `Computed on ${rp.date}`;
    const items = [
      ["5K", rp.time_5k],
      ["10K", rp.time_10k],
      ["Half Marathon", rp.time_half_marathon],
      ["Marathon", rp.time_marathon],
    ];
    for (const [dist, time] of items) {
      container.appendChild(
        el("div", { class: "race-tile" }, [
          el("div", { class: "race-dist", text: dist }),
          el("div", { class: "race-time", text: time || "—" }),
        ])
      );
    }
  }

  function renderPersonalRecords(data) {
    const container = $("pr-list");
    container.replaceChildren();
    const prs = data.personal_records || [];
    $("pr-sub").textContent = `${prs.length} stored records`;
    if (!prs.length) {
      container.appendChild(el("p", { class: "empty-state", text: "No personal records synced yet." }));
      return;
    }

    for (const pr of prs) {
      const subParts = [pr.activity_type ? fmtSport(pr.activity_type) : null, pr.pr_date].filter(Boolean);
      container.appendChild(
        el("div", { class: "list-row" }, [
          el("div", {}, [
            el("div", { class: "list-title", text: pr.label }),
            el("div", { class: "list-sub", text: subParts.join(" · ") || "Garmin PR" }),
          ]),
          el("div", { class: "list-val", text: pr.formatted_value }),
        ])
      );
    }
  }

  function renderEvents(data) {
    const container = $("events-list");
    container.replaceChildren();
    const events = data.events || [];
    const upcoming = events.filter((e) => e.is_upcoming);
    $("events-sub").textContent = `${upcoming.length} upcoming · ${events.length} total`;

    if (!events.length) {
      container.appendChild(el("p", { class: "empty-state", text: "No calendar events scheduled in Garmin Connect." }));
      return;
    }

    for (const ev of events) {
      const meta = [
        ev.date,
        ev.distance_km != null ? `${ev.distance_km} km` : null,
        ev.location,
      ].filter(Boolean).join(" · ");
      container.appendChild(
        el("div", { class: "list-row" }, [
          el("div", {}, [
            el("div", { class: "list-title", text: ev.title || "Untitled event" }),
            el("div", { class: "list-sub", text: meta }),
          ]),
          el("span", {
            class: ev.is_race ? "pill pill-green" : "pill",
            text: ev.is_race ? "RACE" : "Event",
          }),
        ])
      );
    }
  }

  function renderDailyTable(data) {
    const thead = $("daily-thead");
    const tbody = $("daily-tbody");
    tbody.replaceChildren();

    const showReadiness = hasReadinessSupport(data);
    const cols = [
      el("th", { text: "Date" }),
      ...(showReadiness ? [el("th", { class: "num", text: "Readiness" })] : []),
      el("th", { class: "num", text: "Sleep" }),
      el("th", { class: "num", text: "HRV" }),
      el("th", { class: "num", text: "RHR / Peak HR" }),
      el("th", { class: "num", text: "Body Battery" }),
      el("th", { class: "num", text: "Stress (Avg / Peak)" }),
      el("th", { class: "num", text: "Steps" }),
      el("th", { class: "num", text: "Active kcal" }),
    ];
    thead.replaceChildren(el("tr", {}, cols));

    const rows = [...(data.daily_metrics || [])].reverse();
    $("daily-table-count").textContent = `${rows.length} days`;

    for (const m of rows) {
      const sleepStr = m.sleep_duration_mins != null
        ? `${fmtDuration(m.sleep_duration_mins)}${m.sleep_score != null ? ` (${m.sleep_score})` : ""}`
        : fmtNum(m.sleep_score);
      const hrvStr = m.hrv_last_night_avg != null
        ? `${m.hrv_last_night_avg} ms`
        : (m.hrv_status || "—");
      const hrStr = m.rhr != null || m.hr_max != null
        ? `${m.rhr ?? "?"} / ${m.hr_max ?? "?"}${m.hr_max_time ? ` @ ${m.hr_max_time}` : ""}`
        : "—";
      const bbStr = m.body_battery_lowest != null && m.body_battery_highest != null
        ? `${m.body_battery_lowest}–${m.body_battery_highest}`
        : (m.body_battery_charged != null ? `+${m.body_battery_charged}/-${m.body_battery_drained ?? "?"}` : "—");
      const stressStr = m.stress_avg != null
        ? `${m.stress_avg} / ${m.stress_max ?? "?"}${m.stress_max_time ? ` @ ${m.stress_max_time}` : ""}`
        : "—";

      const cells = [
        el("td", { text: m.date }),
        ...(showReadiness ? [el("td", { class: "num", text: fmtNum(m.training_readiness) })] : []),
        el("td", { class: "num", text: sleepStr }),
        el("td", { class: "num", text: hrvStr }),
        el("td", { class: "num", text: hrStr }),
        el("td", { class: "num", text: bbStr }),
        el("td", { class: "num", text: stressStr }),
        el("td", { class: "num", text: fmtNum(m.steps) }),
        el("td", { class: "num", text: fmtNum(m.calories_active) }),
      ];
      tbody.appendChild(el("tr", {}, cells));
    }
  }

  // ---------- Load dashboard ----------
  async function loadDashboard() {
    try {
      const res = await fetch("/api/dashboard?days=30&activities=100");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      state.data = await res.json();
      renderHero(state.data);
      renderKpis(state.data);
      renderChart(state.data);
      renderActivities(state.data);
      renderRacePredictions(state.data);
      renderPersonalRecords(state.data);
      renderEvents(state.data);
      renderDailyTable(state.data);
    } catch (err) {
      showToast(`Failed to load dashboard data: ${err.message}`, "err");
    }
  }

  // ---------- Sync Garmin ----------
  $("btn-sync").addEventListener("click", async () => {
    const btn = $("btn-sync");
    const icon = btn.querySelector(".sync-icon");
    const label = $("btn-sync-label");
    btn.disabled = true;
    icon.classList.add("spin");
    label.textContent = "Syncing…";

    try {
      const res = await fetch("/api/sync", { method: "POST" });
      const payload = await res.json();
      if (!res.ok) throw new Error(payload.error || `HTTP ${res.status}`);
      showToast(
        `Sync complete: ${payload.new_activities} new activities` +
          (payload.backfilled_days?.length ? `, backfilled ${payload.backfilled_days.length} day(s)` : ""),
        "ok"
      );
      await loadDashboard();
    } catch (err) {
      showToast(`Garmin sync failed: ${err.message}`, "err");
    } finally {
      btn.disabled = false;
      icon.classList.remove("spin");
      label.textContent = "Sync Garmin";
    }
  });

  // ---------- Gemini Coach ----------
  async function askGemini(body, loadingLabel) {
    const out = $("coach-output");
    out.replaceChildren(el("p", { class: "empty-state", text: loadingLabel }));
    try {
      const res = await fetch("/api/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const payload = await res.json();
      if (!res.ok) throw new Error(payload.error || `HTTP ${res.status}`);
      renderMarkdown(out, payload.answer);
      loadMemories();
      loadDiary();
      loadReminders();
      if (activeMemoryTab === "traces") loadTraces();
    } catch (err) {
      out.replaceChildren(el("p", { class: "empty-state", text: `Error: ${err.message}` }));
    }
  }

  $("btn-dsw").addEventListener("click", () => {
    askGemini({ action: "dsw" }, "Asking Gemini to evaluate today's readiness…");
  });

  $("btn-hero-dsw").addEventListener("click", () => {
    $("coach-output").scrollIntoView({ behavior: "smooth", block: "center" });
    askGemini({ action: "dsw" }, "Asking Gemini to evaluate today's readiness…");
  });

  $("form-swap").addEventListener("submit", (e) => {
    e.preventDefault();
    const activity = $("input-swap").value.trim();
    if (!activity) return;
    askGemini({ action: "swap", activity }, `Calculating an equivalent ${activity} workout…`);
  });

  $("form-ask").addEventListener("submit", (e) => {
    e.preventDefault();
    const question = $("input-ask").value.trim();
    if (!question) return;
    askGemini({ action: "ask", question }, "Asking Gemini about your training history…");
  });

  // ---------- Chart tabs & activity filters ----------
  $("chart-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-chart]");
    if (!btn) return;
    state.chartMode = btn.dataset.chart;
    if (state.data) renderChart(state.data);
  });

  $("filter-sport").addEventListener("change", applyActivityFilter);
  $("filter-search").addEventListener("input", applyActivityFilter);

  // ---------- Gemini Context Modal ----------
  async function loadContext(mode) {
    state.contextMode = mode;
    $("context-pre").textContent = "Loading…";
    for (const b of $("context-mode-tabs").querySelectorAll(".seg-btn")) {
      b.classList.toggle("active", b.dataset.mode === mode);
    }
    try {
      const res = await fetch(`/api/context?mode=${encodeURIComponent(mode)}`);
      const payload = await res.json();
      $("context-pre").textContent = payload.context || "";
    } catch (err) {
      $("context-pre").textContent = `Error: ${err.message}`;
    }
  }

  $("btn-context").addEventListener("click", () => {
    $("context-dialog").showModal();
    loadContext(state.contextMode);
  });

  $("btn-close-context").addEventListener("click", () => $("context-dialog").close());
  $("context-dialog").addEventListener("click", (e) => {
    if (e.target === $("context-dialog")) $("context-dialog").close();
  });

  $("context-mode-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-mode]");
    if (btn) loadContext(btn.dataset.mode);
  });

  $("btn-copy-context").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("context-pre").textContent);
      showToast("Copied Gemini prompt context to clipboard.", "ok");
    } catch {
      showToast("Could not copy to clipboard.", "err");
    }
  });

  // ---------- Coach Memory (Add / Inline Edit / Delete) & Recent Chat ----------
  let activeMemoryTab = "facts";
  let editingMemoryId = null;
  let lastMemoryPayload = { memories: [], history: [] };

  function renderMemoryList(items) {
    const list = $("memory-list");
    list.replaceChildren();
    if (!items.length) {
      list.appendChild(
        el("p", {
          class: "empty-state",
          text: "No saved personal notes yet. Add a goal, injury, or preference above (or use /remember in Telegram).",
        })
      );
      return;
    }

    for (const item of items) {
      if (editingMemoryId === item.id) {
        const input = el("input", { type: "text", value: item.fact, "aria-label": "Edit memory fact" });
        const saveBtn = el("button", { class: "btn btn-primary", type: "submit", text: "Save" });
        const cancelBtn = el("button", { class: "btn btn-ghost", type: "button", text: "Cancel" });
        cancelBtn.addEventListener("click", () => {
          editingMemoryId = null;
          renderMemoryList(lastMemoryPayload.memories);
        });
        const form = el("form", { class: "edit-row-form" }, [input, saveBtn, cancelBtn]);
        form.addEventListener("submit", async (e) => {
          e.preventDefault();
          const updated = input.value.trim();
          if (!updated) return;
          try {
            const res = await fetch(`/api/memories/${item.id}`, {
              method: "PUT",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ fact: updated }),
            });
            if (!res.ok) throw new Error((await res.json()).error || `HTTP ${res.status}`);
            editingMemoryId = null;
            showToast(`Updated memory #${item.id}.`, "ok");
            await loadMemories();
          } catch (err) {
            showToast(`Could not update memory: ${err.message}`, "err");
          }
        });
        list.appendChild(el("div", { class: "list-row" }, [form]));
        requestAnimationFrame(() => input.focus());
        continue;
      }

      const editBtn = el("button", { class: "btn btn-secondary", type: "button", text: "Edit" });
      editBtn.addEventListener("click", () => {
        editingMemoryId = item.id;
        renderMemoryList(lastMemoryPayload.memories);
      });

      const delBtn = el("button", { class: "btn btn-ghost", type: "button", text: "Remove" });
      delBtn.addEventListener("click", async () => {
        try {
          const res = await fetch(`/api/memories/${item.id}`, { method: "DELETE" });
          if (!res.ok) throw new Error((await res.json()).error || `HTTP ${res.status}`);
          showToast(`Removed memory #${item.id}.`, "ok");
          await loadMemories();
        } catch (err) {
          showToast(`Could not delete memory: ${err.message}`, "err");
        }
      });

      const metaBits = [
        `#${item.id}`,
        item.category || "general",
        item.source === "auto" ? "auto-remembered" : "manual",
        item.expires_at ? `expires ${item.expires_at}` : null,
        `saved ${item.created_at.slice(0, 10)}`,
      ].filter(Boolean);

      list.appendChild(
        el("div", { class: "list-row" }, [
          el("div", {}, [
            el("div", { class: "list-title", text: item.fact }),
            el("div", { class: "list-sub", text: metaBits.join(" · ") }),
          ]),
          el("div", { class: "row-actions" }, [editBtn, delBtn]),
        ])
      );
    }
  }

  function renderHistoryList(history) {
    const list = $("history-list");
    list.replaceChildren();
    if (!history.length) {
      list.appendChild(
        el("p", { class: "empty-state", text: "No recent conversation turns in the last 24 hours." })
      );
      return;
    }

    for (const msg of history) {
      const source = msg.session_id === "web" ? "Web" : `Telegram (${msg.session_id})`;
      const roleLabel = msg.role === "user" ? "You" : "Coach";
      const pillClass = msg.role === "user" ? "pill pill-accent" : "pill pill-green";
      list.appendChild(
        el("div", { class: "list-row", style: "align-items: flex-start;" }, [
          el("div", { style: "width: 100%;" }, [
            el("div", { style: "display: flex; align-items: center; gap: 8px; flex-wrap: wrap;" }, [
              el("span", { class: pillClass, text: roleLabel }),
              el("span", { class: "list-sub", text: `${source} · ${msg.created_at.replace("T", " ").slice(0, 19)} UTC` }),
            ]),
            el("div", { class: "history-text", text: msg.content }),
          ]),
        ])
      );
    }
  }

  async function loadMemories() {
    try {
      const res = await fetch("/api/memories");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      lastMemoryPayload = await res.json();
      const memCount = (lastMemoryPayload.memories || []).length;
      const histTurns = lastMemoryPayload.history_turns || 0;
      $("btn-memory-label").textContent = memCount > 0 ? `Coach Memory (${memCount})` : "Coach Memory";
      $("memory-sub").textContent = `${memCount} saved fact${memCount === 1 ? "" : "s"} · ${histTurns} recent chat turn${histTurns === 1 ? "" : "s"} (last 24h)`;
      renderMemoryList(lastMemoryPayload.memories || []);
      renderHistoryList(lastMemoryPayload.history || []);
    } catch (err) {
      showToast(`Failed to load Coach Memory: ${err.message}`, "err");
    }
  }

  function renderTraces(traces) {
    const list = $("traces-list");
    list.replaceChildren();
    if (!traces.length) {
      list.appendChild(
        el("p", {
          class: "empty-state",
          text: "No agent tool traces recorded yet. Send a message in Telegram or Web to inspect each ping-pong round.",
        })
      );
      return;
    }

    for (const t of traces) {
      const source = t.session_id === "web" ? "Web" : t.session_id ? `Telegram (${t.session_id})` : "CLI";
      const toolCount = (t.steps || []).length;
      const dur = t.duration_ms != null ? `${(t.duration_ms / 1000).toFixed(2)}s` : "";
      const summary = el("summary", { class: "trace-summary" }, [
        el("div", {}, [
          el("div", { class: "list-title", text: t.user_message.length > 110 ? `${t.user_message.slice(0, 110)}…` : t.user_message }),
          el("div", {
            class: "list-sub",
            text: `${source} · ${t.created_at.replace("T", " ").slice(0, 19)} UTC · ${t.model_used || "unknown"} · ${dur}`,
          }),
        ]),
        el("div", { class: "row-actions" }, [
          el("span", { class: "pill pill-accent", text: `${t.rounds} round${t.rounds === 1 ? "" : "s"}` }),
          el("span", { class: toolCount ? "pill pill-green" : "pill", text: `${toolCount} tool${toolCount === 1 ? "" : "s"}` }),
          t.error ? el("span", { class: "pill pill-rose", text: "Error" }) : null,
        ]),
      ]);

      const bodyChildren = [];
      for (const s of t.steps || []) {
        bodyChildren.push(
          el("div", { class: "trace-step" }, [
            el("div", { style: "display:flex; justify-content:space-between; gap:8px; flex-wrap:wrap;" }, [
              el("strong", { text: `Round ${s.round}: ${s.tool}(${JSON.stringify(s.args || {})})` }),
              el("span", { class: "list-sub", text: `LLM ${s.llm_ms ?? "?"}ms · tool ${s.tool_ms ?? "?"}ms` }),
            ]),
            el("pre", { class: "trace-pre", text: s.result || "" }),
          ])
        );
      }
      if (!toolCount) {
        bodyChildren.push(el("div", { class: "list-sub", text: "No tools called — answered directly from baseline context." }));
      }
      if (t.receipts && t.receipts.length) {
        bodyChildren.push(
          el("div", { class: "trace-step" }, [
            el("strong", { text: "Side effects" }),
            el("div", { class: "history-text", text: t.receipts.join("\n") }),
          ])
        );
      }
      bodyChildren.push(
        el("div", { class: "trace-step" }, [
          el("strong", { text: t.error ? "Error" : "Final Reply" }),
          el("div", { class: "history-text", text: t.error || t.final_reply || "" }),
        ])
      );

      list.appendChild(
        el("details", { class: "trace-card" }, [
          summary,
          el("div", { class: "trace-body" }, bodyChildren),
        ])
      );
    }
  }

  async function loadTraces() {
    try {
      const res = await fetch("/api/traces?limit=25");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const payload = await res.json();
      renderTraces(payload.traces || []);
    } catch (err) {
      showToast(`Failed to load agent traces: ${err.message}`, "err");
    }
  }

  function setMemoryTab(tab) {
    activeMemoryTab = tab;
    for (const b of $("memory-tabs").querySelectorAll(".seg-btn")) {
      const active = b.dataset.memtab === tab;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    }
    $("memory-facts-view").classList.toggle("hidden", tab !== "facts");
    $("memory-history-view").classList.toggle("hidden", tab !== "history");
    $("memory-traces-view").classList.toggle("hidden", tab !== "traces");
    $("btn-clear-all-history").classList.toggle("hidden", tab !== "history");
    $("btn-refresh-traces").classList.toggle("hidden", tab !== "traces");
    if (tab === "traces") loadTraces();
  }

  $("btn-refresh-traces").addEventListener("click", loadTraces);

  $("memory-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-memtab]");
    if (btn) setMemoryTab(btn.dataset.memtab);
  });

  $("btn-memory").addEventListener("click", () => {
    $("memory-section").scrollIntoView({ behavior: "smooth", block: "start" });
    loadMemories();
  });

  $("form-memory").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = $("input-memory");
    const fact = input.value.trim();
    if (!fact) return;
    try {
      const res = await fetch("/api/memories", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ fact }),
      });
      if (!res.ok) throw new Error((await res.json()).error || `HTTP ${res.status}`);
      input.value = "";
      showToast("Saved to Coach Memory.", "ok");
      await loadMemories();
    } catch (err) {
      showToast(`Could not save memory: ${err.message}`, "err");
    }
  });

  $("btn-clear-chat").addEventListener("click", async () => {
    try {
      await fetch("/api/history/clear", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope: "web" }),
      });
      $("coach-output").replaceChildren(
        el("p", { class: "empty-state", text: "Started a fresh conversation (your saved Coach Memory is still active)." })
      );
      showToast("Web conversation history cleared.", "ok");
      await loadMemories();
    } catch (err) {
      showToast(`Failed to clear chat: ${err.message}`, "err");
    }
  });

  $("btn-clear-all-history").addEventListener("click", async () => {
    try {
      await fetch("/api/history/clear", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope: "all" }),
      });
      showToast("Cleared all recent chat history (Web & Telegram). Saved facts kept.", "ok");
      await loadMemories();
    } catch (err) {
      showToast(`Failed to clear chat history: ${err.message}`, "err");
    }
  });

  // ---------- Daily Diary & Habits (Phase 2) ----------
  let activeDiaryTab = "diary";
  let lastDiaryPayload = { today: "", entries: [], carpool: {}, habits: { dates: [], habits: [] } };

  function populateDiaryForm(dateStr) {
    const entry = (lastDiaryPayload.entries || []).find((e) => e.date === dateStr);
    $("diary-date").value = dateStr || lastDiaryPayload.today || "";
    if (!entry) {
      $("diary-office").value = "";
      $("diary-commute").value = "";
      $("diary-stress").value = "";
      $("diary-fasting").checked = false;
      $("diary-summary").value = "";
      return;
    }
    $("diary-office").value =
      entry.went_to_office === 1 ? "office" : entry.went_to_office === 0 ? "home" : "";
    $("diary-commute").value = entry.commute_with || "";
    $("diary-stress").value = entry.perceived_stress != null ? String(entry.perceived_stress) : "";
    $("diary-fasting").checked = entry.intermittent_fasting === 1;
    $("diary-summary").value = entry.summary || "";
  }

  function renderDiaryList(payload) {
    const carpoolEl = $("carpool-summary");
    carpoolEl.replaceChildren();
    const cp = payload.carpool || {};
    const partners = Object.entries(cp.commute_partners || {}).sort((a, b) => b[1] - a[1]);
    if (cp.office_days || cp.home_days) {
      carpoolEl.classList.remove("hidden");
      carpoolEl.appendChild(el("span", { class: "pill pill-accent", text: `30d Office: ${cp.office_days || 0}d` }));
      carpoolEl.appendChild(el("span", { class: "pill", text: `Home: ${cp.home_days || 0}d` }));
      for (const [name, cnt] of partners) {
        carpoolEl.appendChild(el("span", { class: "pill pill-violet", text: `🚗 ${name} (${cnt}×)` }));
      }
    } else {
      carpoolEl.classList.add("hidden");
    }

    const list = $("diary-list");
    list.replaceChildren();
    const entries = payload.entries || [];
    if (!entries.length) {
      list.appendChild(
        el("p", { class: "empty-state", text: "No diary entries yet. Log your day above or message the Telegram bot." })
      );
      return;
    }

    for (const e of entries) {
      const pills = [el("span", { class: "pill", text: e.date })];
      if (e.went_to_office === 1) {
        const label = e.commute_with ? `Office · w/ ${e.commute_with}` : "Office";
        pills.push(el("span", { class: "pill pill-accent", text: label }));
      } else if (e.went_to_office === 0) {
        pills.push(el("span", { class: "pill", text: "Home" }));
      }
      if (e.perceived_stress != null) {
        const cls = e.perceived_stress >= 4 ? "pill pill-rose" : e.perceived_stress <= 2 ? "pill pill-green" : "pill pill-amber";
        pills.push(el("span", { class: cls, text: `Stress ${e.perceived_stress}/5` }));
      }
      if (e.intermittent_fasting === 1) {
        pills.push(el("span", { class: "pill pill-green", text: "IF ✓" }));
      }

      const row = el("div", { class: "list-row diary-row", title: "Click to load this day into the form" }, [
        el("div", { style: "width: 100%;" }, [
          el("div", { style: "display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 4px;" }, pills),
          e.summary ? el("div", { class: "list-title", text: e.summary }) : null,
        ]),
      ]);
      row.addEventListener("click", () => {
        populateDiaryForm(e.date);
        $("diary-summary").focus();
      });
      list.appendChild(row);
    }
  }

  function renderHabitsList(payload) {
    const list = $("habits-list");
    list.replaceChildren();
    const today = payload.today;
    const habits = payload.habits?.habits || [];
    if (!habits.length) {
      list.appendChild(el("p", { class: "empty-state", text: "No habits configured yet. Add one above." }));
      return;
    }

    for (const h of habits) {
      const doneToday = Boolean(h.logs?.[today]?.completed);
      const toggleBtn = el("button", {
        type: "button",
        class: doneToday ? "btn btn-primary" : "btn btn-secondary",
        text: doneToday ? "Done today ✓" : "Mark today",
      });
      toggleBtn.addEventListener("click", async () => {
        try {
          const res = await fetch("/api/habits/log", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ habit_id: h.id, date: today, completed: !doneToday }),
          });
          if (!res.ok) throw new Error((await res.json()).error || `HTTP ${res.status}`);
          await loadDiary();
        } catch (err) {
          showToast(`Could not log habit: ${err.message}`, "err");
        }
      });

      const archiveBtn = el("button", { type: "button", class: "btn btn-ghost", text: "Archive" });
      archiveBtn.addEventListener("click", async () => {
        try {
          const res = await fetch(`/api/habits/${h.id}`, { method: "DELETE" });
          if (!res.ok) throw new Error((await res.json()).error || `HTTP ${res.status}`);
          showToast(`Archived habit "${h.name}".`, "ok");
          await loadDiary();
        } catch (err) {
          showToast(`Could not archive habit: ${err.message}`, "err");
        }
      });

      list.appendChild(
        el("div", { class: "list-row" }, [
          el("div", {}, [
            el("div", { class: "list-title", text: h.name }),
            el("div", {
              class: "list-sub",
              text: `${h.schedule} · ${h.completed_in_window || 0} completed in last 14d`,
            }),
          ]),
          el("div", { class: "row-actions" }, [toggleBtn, archiveBtn]),
        ])
      );
    }
  }

  async function loadDiary() {
    try {
      const res = await fetch("/api/diary?days=14");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      lastDiaryPayload = await res.json();
      const targetDate = $("diary-date").value || lastDiaryPayload.today;
      populateDiaryForm(targetDate);
      renderDiaryList(lastDiaryPayload);
      renderHabitsList(lastDiaryPayload);
      const count = (lastDiaryPayload.entries || []).length;
      const habitCount = (lastDiaryPayload.habits?.habits || []).length;
      $("diary-sub").textContent = `${count} logged day${count === 1 ? "" : "s"} (last 14d) · ${habitCount} active habit${habitCount === 1 ? "" : "s"}`;
    } catch (err) {
      showToast(`Failed to load diary: ${err.message}`, "err");
    }
  }

  $("diary-date").addEventListener("change", (e) => populateDiaryForm(e.target.value));

  $("diary-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-diarytab]");
    if (!btn) return;
    activeDiaryTab = btn.dataset.diarytab;
    for (const b of $("diary-tabs").querySelectorAll(".seg-btn")) {
      const active = b.dataset.diarytab === activeDiaryTab;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    }
    $("diary-log-view").classList.toggle("hidden", activeDiaryTab !== "diary");
    $("diary-habits-view").classList.toggle("hidden", activeDiaryTab !== "habits");
  });

  $("form-diary").addEventListener("submit", async (e) => {
    e.preventDefault();
    const officeVal = $("diary-office").value;
    const stressVal = $("diary-stress").value;
    const payload = {
      date: $("diary-date").value || undefined,
      went_to_office: officeVal === "office" ? true : officeVal === "home" ? false : null,
      commute_with: $("diary-commute").value.trim(),
      perceived_stress: stressVal ? Number(stressVal) : null,
      intermittent_fasting: $("diary-fasting").checked,
      summary: $("diary-summary").value.trim(),
    };
    try {
      const res = await fetch("/api/diary", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      showToast(`Saved diary for ${data.entry.date}.`, "ok");
      await loadDiary();
    } catch (err) {
      showToast(`Could not save diary: ${err.message}`, "err");
    }
  });

  $("form-habit").addEventListener("submit", async (e) => {
    e.preventDefault();
    const name = $("habit-name").value.trim();
    const schedule = $("habit-schedule").value.trim() || "daily";
    if (!name) return;
    try {
      const res = await fetch("/api/habits", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, schedule }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      $("habit-name").value = "";
      showToast(`Added habit "${data.habit.name}".`, "ok");
      await loadDiary();
    } catch (err) {
      showToast(`Could not add habit: ${err.message}`, "err");
    }
  });

  // ---------- Smart Reminders (Phase 3) ----------
  function renderRemindersList(items) {
    const list = $("reminders-list");
    list.replaceChildren();
    const activeCount = items.filter((r) => r.status === "active").length;
    $("btn-diary-label").textContent = activeCount > 0 ? `Diary & Reminders (${activeCount})` : "Diary & Reminders";
    $("reminders-sub").textContent = `${activeCount} active reminder${activeCount === 1 ? "" : "s"}`;

    if (!items.length) {
      list.appendChild(
        el("p", { class: "empty-state", text: "No reminders yet. Add one above or tell the Telegram bot." })
      );
      return;
    }

    const nowIso = new Date().toISOString().slice(0, 16).replace("T", " ");
    for (const r of items) {
      const isDone = r.status !== "active";
      const pills = [el("span", { class: "pill", text: `#${r.id}` })];
      const dueClass = isDone
        ? "pill pill-green"
        : r.due_at <= nowIso
          ? "pill pill-rose"
          : "pill pill-accent";
      pills.push(el("span", { class: dueClass, text: isDone ? `Done · ${r.due_at}` : r.due_at }));
      if (r.recurrence) pills.push(el("span", { class: "pill pill-violet", text: `🔁 ${r.recurrence}` }));
      if (r.advance_days) pills.push(el("span", { class: "pill pill-amber", text: `warn -${r.advance_days}d` }));
      if (r.snoozed_until && !isDone) pills.push(el("span", { class: "pill", text: `💤 ${r.snoozed_until}` }));

      const actions = [];
      if (!isDone) {
        const doneBtn = el("button", { type: "button", class: "btn btn-primary", text: "Done" });
        doneBtn.addEventListener("click", async () => {
          try {
            const res = await fetch(`/api/reminders/${r.id}/done`, { method: "POST" });
            const data = await res.json();
            if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
            showToast(
              data.reminder.advanced_recurring
                ? `Advanced #${r.id} → next due ${data.reminder.due_at}`
                : `Marked reminder #${r.id} done.`,
              "ok"
            );
            await loadReminders();
          } catch (err) {
            showToast(`Could not complete reminder: ${err.message}`, "err");
          }
        });

        const snooze1d = el("button", { type: "button", class: "btn btn-secondary", text: "+1d" });
        snooze1d.addEventListener("click", async () => {
          try {
            const res = await fetch(`/api/reminders/${r.id}/snooze`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ days: 1 }),
            });
            if (!res.ok) throw new Error((await res.json()).error || `HTTP ${res.status}`);
            showToast(`Snoozed #${r.id} by 1 day.`, "ok");
            await loadReminders();
          } catch (err) {
            showToast(`Could not snooze reminder: ${err.message}`, "err");
          }
        });

        const snooze7d = el("button", { type: "button", class: "btn btn-secondary", text: "+1w" });
        snooze7d.addEventListener("click", async () => {
          try {
            const res = await fetch(`/api/reminders/${r.id}/snooze`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ days: 7 }),
            });
            if (!res.ok) throw new Error((await res.json()).error || `HTTP ${res.status}`);
            showToast(`Snoozed #${r.id} by 1 week.`, "ok");
            await loadReminders();
          } catch (err) {
            showToast(`Could not snooze reminder: ${err.message}`, "err");
          }
        });

        actions.push(doneBtn, snooze1d, snooze7d);
      }

      const delBtn = el("button", { type: "button", class: "btn btn-ghost", text: "Delete" });
      delBtn.addEventListener("click", async () => {
        try {
          const res = await fetch(`/api/reminders/${r.id}`, { method: "DELETE" });
          if (!res.ok) throw new Error((await res.json()).error || `HTTP ${res.status}`);
          showToast(`Deleted reminder #${r.id}.`, "ok");
          await loadReminders();
        } catch (err) {
          showToast(`Could not delete reminder: ${err.message}`, "err");
        }
      });
      actions.push(delBtn);

      list.appendChild(
        el("div", { class: "list-row" }, [
          el("div", {}, [
            el("div", { style: "display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 4px;" }, pills),
            el("div", { class: "list-title", text: r.title }),
            r.notes ? el("div", { class: "list-sub", text: r.notes }) : null,
          ]),
          el("div", { class: "row-actions" }, actions),
        ])
      );
    }
  }

  async function loadReminders() {
    try {
      const includeDone = $("reminders-show-done").checked ? "1" : "0";
      const res = await fetch(`/api/reminders?include_done=${includeDone}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const payload = await res.json();
      renderRemindersList(payload.reminders || []);
    } catch (err) {
      showToast(`Failed to load reminders: ${err.message}`, "err");
    }
  }

  $("reminders-show-done").addEventListener("change", loadReminders);

  $("btn-diary-jump").addEventListener("click", () => {
    $("diary-reminders-grid").scrollIntoView({ behavior: "smooth", block: "start" });
    loadDiary();
    loadReminders();
  });

  $("form-reminder").addEventListener("submit", async (e) => {
    e.preventDefault();
    const title = $("rem-title").value.trim();
    const due_at = $("rem-due").value.trim();
    if (!title || !due_at) return;
    try {
      const res = await fetch("/api/reminders", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title,
          due_at,
          recurrence: $("rem-recurrence").value || null,
          advance_days: $("rem-advance").value.trim() || null,
          notes: $("rem-notes").value.trim() || null,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
      $("rem-title").value = "";
      $("rem-due").value = "";
      $("rem-recurrence").value = "";
      $("rem-advance").value = "";
      $("rem-notes").value = "";
      showToast(`Created reminder #${data.reminder.id}: ${data.reminder.title}`, "ok");
      await loadReminders();
    } catch (err) {
      showToast(`Could not create reminder: ${err.message}`, "err");
    }
  });

  loadDashboard();
  loadMemories();
  loadDiary();
  loadReminders();
})();

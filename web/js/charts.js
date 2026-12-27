/* ================= ECharts Swift Charts 风格图表层（双主题） ================= */
function chartPalette() {
  const dark = State.theme === "dark";
  return dark ? {
    charge: "#3b82f6", chargeSoft: "rgba(59,130,246,0.16)", chargeLight: "#60a5fa",
    discharge: "#10b981", dischargeSoft: "rgba(16,185,129,0.16)", dischargeLight: "#34d399",
    accent: "#60a5fa", accentSoft: "rgba(59,130,246,0.22)",
    price: "#f59e0b", soc: "#94a3b8", warning: "#fbbf24",
    temp: "#f43f5e", thermalSoft: "rgba(244,63,94,0.18)", thermalZero: "rgba(244,63,94,0.01)",
    ambient: "#60a5fa", load: "#60a5fa", loadAct: "#cbd5e1",
    text: "#94a3b8", label3: "#94a3b8", title: "#f1f5f9",
    grid: "rgba(148,163,184,0.14)", axis: "rgba(148,163,184,0.24)",
    peakBand: "rgba(245,158,11,0.08)", valleyBand: "rgba(59,130,246,0.07)",
    valleyLabel: "#7dd3fc",
    tooltipBg: "rgba(15,23,42,0.92)", tooltipBorder: "#334155",
    tooltipRim: "inset 0 1px 0 rgba(255,255,255,0.08)",
    tooltipShadow: "0 16px 36px -8px rgba(0,0,0,0.72)",
    cardSolid: "#111827",
    seq: ["#10b981", "#3b82f6", "#f59e0b", "#f43f5e", "#a78bfa"],
  } : {
    charge: "#2563eb", chargeSoft: "rgba(37,99,235,0.12)", chargeLight: "#60a5fa",
    discharge: "#10b981", dischargeSoft: "rgba(16,185,129,0.12)", dischargeLight: "#34d399",
    accent: "#005ec4", accentSoft: "rgba(0,94,196,0.12)",
    price: "#d97706", soc: "#475569", warning: "#b45309",
    temp: "#e11d48", thermalSoft: "rgba(225,29,72,0.12)", thermalZero: "rgba(225,29,72,0.01)",
    ambient: "#2563eb", load: "#0f172a", loadAct: "#64748b",
    text: "#475569", label3: "#526074", title: "#0f172a",
    grid: "rgba(148,163,184,0.24)", axis: "rgba(148,163,184,0.38)",
    peakBand: "rgba(245,158,11,0.07)", valleyBand: "rgba(37,99,235,0.05)",
    valleyLabel: "#1d4ed8",
    tooltipBg: "rgba(255,255,255,0.95)", tooltipBorder: "#e2e8f0",
    tooltipRim: "inset 0 1px 0 rgba(255,255,255,0.9)",
    tooltipShadow: "0 14px 32px -10px rgba(15,23,42,0.18), 0 2px 6px rgba(15,23,42,0.06)",
    cardSolid: "#ffffff",
    seq: ["#10b981", "#2563eb", "#d97706", "#e11d48", "#6366f1"],
  };
}

const AX_TEXT = () => ({
  color: chartPalette().label3,
  fontSize: 11,
  fontFamily: "'IBM Plex Mono',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace",
});

function glassTooltip(overrides = {}) {
  const p = chartPalette();
  return Object.assign({
    trigger: "axis",
    confine: true,
    backgroundColor: p.tooltipBg,
    borderColor: p.tooltipBorder,
    borderWidth: 1,
    padding: [11, 14],
    textStyle: {
      color: p.title,
      fontSize: 12,
      fontFamily: "'IBM Plex Sans',-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif",
    },
    extraCssText:
      `backdrop-filter:blur(24px) saturate(200%);-webkit-backdrop-filter:blur(24px) saturate(200%);` +
      `border-radius:15px;box-shadow:${p.tooltipShadow},${p.tooltipRim};font-variant-numeric:tabular-nums;min-width:176px;`,
    axisPointer: {
      type: "line",
      lineStyle: { color: p.label3, width: 1, type: [2, 3] },
    },
  }, overrides);
}

function ttHeader(title, right) {
  const p = chartPalette();
  return `<div style="display:flex;justify-content:space-between;align-items:center;gap:14px;font-weight:600;color:${p.title};margin-bottom:6px;padding-bottom:5px;border-bottom:1px solid ${p.grid};font-variant-numeric:tabular-nums;"><span>${esc(title)}</span>${right ? `<span style="color:${p.text};font-weight:500;">${esc(right)}</span>` : ""}</div>`;
}
function ttRow(label, value, dotColor) {
  const p = chartPalette();
  const dot = dotColor ? `<span style="display:inline-block;width:7px;height:7px;border-radius:999px;background:${dotColor};margin-right:6px;vertical-align:middle;"></span>` : "";
  return `<div style="display:flex;justify-content:space-between;align-items:center;gap:16px;margin-top:3px;font-size:12px;"><span style="color:${p.text};">${dot}${esc(label)}</span><strong style="color:${p.title};font-weight:600;font-variant-numeric:tabular-nums;">${esc(value)}</strong></div>`;
}

function chartOption() {
  const p = chartPalette();
  const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  return {
    animationDuration: reduce ? 0 : 220,
    animationEasing: "cubicOut",
    textStyle: {
      color: p.text,
      fontFamily: "'IBM Plex Sans',-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif",
      fontSize: 11,
    },
    tooltip: glassTooltip(),
  };
}

function mountChart(el, option) {
  const inst = echarts.init(el, null, { renderer: "canvas" });
  inst.setOption(option);
  State.charts.push(inst);
  el.__chart = inst;
  const ro = _ensureChartObserver();
  if (ro) ro.observe(el);
  return inst;
}

let _chartRO = null;
const _chartSizes = new WeakMap();

function _ensureChartObserver() {
  if (_chartRO) return _chartRO;
  if (typeof ResizeObserver === "undefined") return null;
  _chartRO = new ResizeObserver((entries) => {
    for (const en of entries) {
      const el = en.target;
      const box = en.contentRect;
      const prev = _chartSizes.get(el);
      if (prev && prev.w === box.width && prev.h === box.height) continue;
      _chartSizes.set(el, { w: box.width, h: box.height });
      const inst = el.__chart;
      if (!inst || box.width <= 0 || box.height <= 0) continue;
      requestAnimationFrame(() => { try { inst.resize(); } catch (e) { /* 已销毁 */ } });
    }
  });
  return _chartRO;
}

function unmountChart(inst) {
  if (!inst) return;
  const el = inst.getDom ? inst.getDom() : null;
  if (el) {
    if (_chartRO) _chartRO.unobserve(el);
    _chartSizes.delete(el);
    try { delete el.__chart; } catch (e) { el.__chart = null; }
  }
  try { inst.dispose(); } catch (e) { console.warn("[unmountChart]", e); }
}

function hasChartObserver() { return typeof ResizeObserver !== "undefined"; }
function reflowCharts() {
  requestAnimationFrame(() => State.charts.forEach((c) => { try { c.resize(); } catch (e) { /* 已销毁 */ } }));
}

function drMarkAreas(windows, hoursRaw, hasDrRev) {
  const p = chartPalette();
  return windows.map((w) => {
    const sIdx = _nearestHourIdx(hoursRaw, w.start);
    const eIdx = _nearestHourIdx(hoursRaw, w.end);
    if (sIdx < 0 || eIdx < 0 || eIdx <= sIdx) return null;
    return [
      {
        xAxis: sIdx,
        itemStyle: { color: hasDrRev ? p.dischargeSoft : "rgba(118,118,128,0.06)" },
        label: hasDrRev
          ? { show: true, position: "insideTop", color: p.discharge, fontSize: 10, fontWeight: 600, formatter: "DR" }
          : { show: false },
      },
      { xAxis: eIdx },
    ];
  }).filter(Boolean);
}

/* ---------- 小时标签格式化（将后端小数小时 13.75 转为 "13:45"） ---------- */
function fmtHour(h) {
  if (typeof h === "number" && Number.isFinite(h)) {
    const totalMin = Math.round(h * 60);
    const hh = Math.floor(totalMin / 60) % 24;
    const mm = totalMin % 60;
    return `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}`;
  }
  const s = String(h ?? "");
  return /^\d{1,2}:\d{2}/.test(s) ? s.slice(0, 5) : s;
}
function fmtHours(arr) { return (arr || []).map(fmtHour); }
function _nearestHourIdx(hoursRaw, targetHour) {
  if (!Array.isArray(hoursRaw) || !hoursRaw.length) return -1;
  const tgt = Number(targetHour);
  if (!Number.isFinite(tgt)) return -1;
  let best = 0, bestDiff = Infinity;
  for (let i = 0; i < hoursRaw.length; i++) {
    const diff = Math.abs(Number(hoursRaw[i]) - tgt);
    if (diff < bestDiff) { bestDiff = diff; best = i; }
  }
  return best;
}
function _hourTickInterval(n) {
  const isNarrow = typeof window !== "undefined" && window.innerWidth < 520;
  if (n >= 80) return isNarrow ? 23 : 15; // 窄屏每6小时，桌面每4小时整点刻度
  if (n >= 40) return isNarrow ? 11 : 7;
  return Math.max(0, Math.floor(n / 6) - 1);
}
function _niceSymLimit(maxAbs) {
  if (maxAbs <= 500) return 600;
  if (maxAbs <= 1000) return 1000;
  return Math.ceil(maxAbs / 500) * 500;
}
function _movingSmooth(arr, passes = 2) {
  if (!Array.isArray(arr) || arr.length < 5) return arr;
  let cur = arr.slice();
  for (let pass = 0; pass < passes; pass++) {
    cur = cur.map((v, i) => {
      if (i === 0 || i === cur.length - 1) return v;
      return Number((cur[i - 1] * 0.25 + v * 0.5 + cur[i + 1] * 0.25).toFixed(2));
    });
  }
  return cur;
}

/* ---------- 通用坐标轴（Swift Charts：隐藏垂直网格与硬轴线，仅极淡水平虚线） ---------- */
function axis(opts = {}) {
  const p = chartPalette();
  const isValue = (opts.type || "category") === "value";
  return Object.assign({
    axisLine: { show: false },
    axisTick: { show: false },
    axisLabel: AX_TEXT(),
    splitLine: isValue
      ? { show: true, lineStyle: { color: p.grid, type: [3, 4], width: 1 } }
      : { show: false },
  }, opts);
}

/* 从电价数组精确按索引推导峰/谷背景带，避免数字/字符串 xAxis 错位；只标注最宽的谷段与峰段 */
function tariffMarkAreas(prices, highlightRange) {
  const p = chartPalette();
  const areas = [];
  if (Array.isArray(prices) && prices.length > 0) {
    const uniq = Array.from(new Set(prices.map((v) => Number(v).toFixed(2)))).map(Number).sort((a, b) => a - b);
    const valleyTh = uniq[0] + 0.05;
    const peakTh = uniq.length >= 3 ? uniq[uniq.length - 2] - 0.02 : uniq[uniq.length - 1] - 0.05;
    const segs = [];
    let i = 0;
    while (i < prices.length) {
      const v = Number(prices[i]);
      const kind = v <= valleyTh ? "valley" : (v >= peakTh ? "peak" : null);
      if (!kind) { i++; continue; }
      let j = i;
      while (j + 1 < prices.length) {
        const nv = Number(prices[j + 1]);
        const nk = nv <= valleyTh ? "valley" : (nv >= peakTh ? "peak" : null);
        if (nk !== kind) break;
        j++;
      }
      segs.push({ kind, s: i, e: j, span: j - i + 1, price: Number(prices[i]) });
      i = j + 1;
    }
    const isNarrow = typeof window !== "undefined" && window.innerWidth < 520;
    segs.forEach((g) => {
      const isPeak = g.kind === "peak";
      const showLbl = !isNarrow && g.span >= Math.max(6, Math.floor(prices.length * 0.08));
      areas.push([
        {
          xAxis: g.s,
          itemStyle: { color: isPeak ? p.peakBand : p.valleyBand },
          label: showLbl ? {
            show: true, position: "top", distance: 10,
            color: isPeak ? p.warning : (p.valleyLabel || p.charge), fontSize: 10.5, fontWeight: 600,
            formatter: `${isPeak ? "峰段" : "谷段"} ¥${g.price.toFixed(2)}`,
          } : { show: false },
        },
        { xAxis: g.e },
      ]);
    });
  }
  if (highlightRange && highlightRange.length === 2) {
    const s = Math.max(0, highlightRange[0]);
    const e = Math.max(s, highlightRange[1]);
    areas.push([{ xAxis: s, itemStyle: { color: p.accentSoft }, label: { show: false } }, { xAxis: e }]);
  }
  return areas;
}

function fmtPowerTick(v, yLim) {
  if (Math.abs(v) < 1) return "0";
  if (yLim >= 1000) {
    const mw = v / 1000;
    return `${mw > 0 ? "+" : ""}${Math.abs(mw % 1) < 0.01 ? mw.toFixed(0) : mw.toFixed(1)} MW`;
  }
  return `${v > 0 ? "+" : ""}${Math.round(v)} kW`;
}

/* 快捷缩放窗口区间：[startHour, endHour] */
function zoomWindowBounds(hoursRaw, zoomWindow) {
  if (!Array.isArray(hoursRaw) || !hoursRaw.length) return [0, 100];
  if (zoomWindow === "peak") {
    const s = _nearestHourIdx(hoursRaw, 13);
    const e = _nearestHourIdx(hoursRaw, 19);
    if (e > s) return [s / Math.max(1, hoursRaw.length - 1) * 100, e / Math.max(1, hoursRaw.length - 1) * 100];
  } else if (zoomWindow === "valley") {
    const s = _nearestHourIdx(hoursRaw, 0);
    const e = _nearestHourIdx(hoursRaw, 6);
    if (e > s) return [s / Math.max(1, hoursRaw.length - 1) * 100, e / Math.max(1, hoursRaw.length - 1) * 100];
  }
  return [0, 100];
}

/* ========== 图1：总览 24h 主调度流图（功率柱 + 分时电价阶梯线 + SOC + 点击联动） ========== */
function chartSched24(el, d, highlightRange = null, opts = {}) {
  const p = chartPalette();
  const s = d.series;
  const hoursRaw = s.hours || [];
  const hours = fmtHours(hoursRaw);
  const netPower = s.discharge_power.map((dis, i) => Number((dis - (s.charge_power[i] || 0)).toFixed(1)));
  const maxAbs = Math.max(500, ...netPower.map((v) => Math.abs(v)));
  const yLim = _niceSymLimit(maxAbs);
  const interval = opts.zoomWindow && opts.zoomWindow !== "all" ? 3 : _hourTickInterval(hours.length);
  const [zStart, zEnd] = zoomWindowBounds(hoursRaw, opts.zoomWindow || "all");
  const showPrice = opts.showPrice !== false && Array.isArray(s.price) && s.price.length === hours.length;
  const priceMax = showPrice ? Math.max(1.6, Math.ceil(Math.max(...s.price) * 10) / 10 + 0.2) : 1.6;
  const hasDrRev = Boolean(d.waterfall && d.waterfall.y && d.waterfall.y[1] > 0.01);
  const areas = tariffMarkAreas(s.price, highlightRange);
  if (d.dr_windows && d.dr_windows.length) areas.push(...drMarkAreas(d.dr_windows, hoursRaw, hasDrRev));

  const series = [
    {
      name: "充放电功率",
      type: "bar",
      yAxisIndex: 0,
      z: 2,
      barMaxWidth: 16,
      barWidth: hours.length > 36 ? "68%" : "54%",
      cursor: opts.onSlotClick ? "pointer" : "default",
      data: netPower.map((v) => ({
        value: v,
        itemStyle: v >= 0
          ? { color: p.discharge, opacity: 0.88, borderRadius: [4, 4, 0, 0] }
          : { color: p.charge, opacity: 0.84, borderRadius: [0, 0, 4, 4] },
      })),
      markLine: {
        silent: true, symbol: "none",
        lineStyle: { color: p.axis, width: 1, type: "solid" },
        label: { show: false },
        data: [{ yAxis: 0 }],
      },
      markArea: areas.length ? { silent: true, data: areas } : undefined,
    },
    {
      name: "SOC",
      type: "line",
      yAxisIndex: 1,
      z: 3,
      data: s.soc,
      smooth: 0.4,
      symbol: "circle",
      symbolSize: 5,
      showSymbol: false,
      lineStyle: { color: p.soc, width: 2, cap: "round" },
      itemStyle: { color: p.soc, borderColor: p.cardSolid, borderWidth: 1.5 },
    },
  ];
  if (showPrice) {
    series.push({
      name: "分时电价",
      type: "line",
      yAxisIndex: 2,
      z: 4,
      step: "end",
      data: s.price,
      symbol: "none",
      lineStyle: { color: p.price, width: 1.8, type: [4, 3] },
      itemStyle: { color: p.price },
    });
  }

  const opt = {
    ...chartOption(),
    grid: { left: 10, right: 14, top: 42, bottom: 16, containLabel: true },
    dataZoom: opts.zoomWindow && opts.zoomWindow !== "all"
      ? [{ type: "inside", xAxisIndex: 0, start: zStart, end: zEnd }]
      : undefined,
    xAxis: axis({
      type: "category",
      data: hours,
      axisLabel: { ...AX_TEXT(), interval },
    }),
    yAxis: [
      axis({
        type: "value",
        min: -yLim,
        max: yLim,
        interval: yLim / 2,
        axisLabel: { ...AX_TEXT(), formatter: (v) => fmtPowerTick(v, yLim) },
      }),
      axis({
        type: "value",
        min: 0,
        max: 100,
        interval: 50,
        splitLine: { show: false },
        axisLabel: { ...AX_TEXT(), formatter: (v) => `${v}%` },
      }),
      {
        type: "value",
        min: 0,
        max: priceMax,
        show: false,
        splitLine: { show: false },
      },
    ],
    tooltip: glassTooltip({
      formatter: (params) => {
        if (!params || !params.length) return "";
        const idx = params[0].dataIndex;
        const pVal = netPower[idx];
        const act = pVal > 0 ? `放电 ${Math.round(pVal)} kW` : (pVal < 0 ? `充电 ${Math.round(Math.abs(pVal))} kW` : "静置 0 kW");
        const actColor = pVal > 0 ? p.discharge : (pVal < 0 ? p.charge : p.text);
        let html = ttHeader(hours[idx], s.price ? `¥${Number(s.price[idx]).toFixed(3)}/kWh` : "");
        html += ttRow("调度功率", act, actColor);
        html += ttRow("电池 SOC", `${Number(s.soc[idx]).toFixed(1)}%`, p.soc);
        if (s.battery_temp && s.battery_temp[idx] !== undefined) {
          html += ttRow("电芯温度", `${Number(s.battery_temp[idx]).toFixed(2)}°C`, s.battery_temp[idx] >= 45 ? p.temp : p.discharge);
        }
        if (s.load_forecast && s.load_forecast[idx] !== undefined) {
          html += ttRow("预测负荷", `${Math.round(s.load_forecast[idx])} kW`, p.label3);
        }
        return html;
      },
    }),
    series,
  };
  const inst = mountChart(el, opt);
  if (typeof opts.onSlotClick === "function") {
    inst.on("click", (params) => {
      if (params && Number.isInteger(params.dataIndex)) opts.onSlotClick(params.dataIndex);
    });
  }
  return inst;
}

/* ========== 图2B：总览 温升安全对比（MILP vs 无热约束 + 45℃/55℃ 双红线） ========== */
function chartTempCompare(el, milpSeries, econSeries) {
  const p = chartPalette();
  const s = milpSeries || {};
  const fHours = fmtHours(s.hours || []);
  const interval = _hourTickInterval(fHours.length);
  const milpT = s.battery_temp || [];
  const econT = econSeries && Array.isArray(econSeries.battery_temp) ? econSeries.battery_temp : null;
  const maxT = Math.max(58, ...milpT, ...(econT || []));
  const series = [
    {
      name: "MILP 热约束电芯温度",
      type: "line",
      data: milpT,
      smooth: 0.35,
      symbol: "none",
      lineStyle: { color: p.discharge, width: 2.3 },
      itemStyle: { color: p.discharge },
      markLine: {
        silent: true, symbol: "none",
        data: [
          {
            yAxis: 45,
            lineStyle: { color: p.price, type: [5, 4], width: 1.4 },
            label: { position: "insideEndTop", color: p.warning, fontSize: 10.5, fontWeight: 600, formatter: "45℃ 降额硬约束" },
          },
          {
            yAxis: 55,
            lineStyle: { color: p.temp, type: "solid", width: 1.5 },
            label: { position: "insideEndTop", color: p.temp, fontSize: 10.5, fontWeight: 600, formatter: "55℃ BMS 停机红线" },
          },
        ],
      },
    },
  ];
  if (econT) {
    series.push({
      name: "无热约束对照温度",
      type: "line",
      data: econT,
      smooth: 0.35,
      symbol: "none",
      lineStyle: { color: p.temp, width: 2, type: [5, 4] },
      itemStyle: { color: p.temp },
    });
  }
  return mountChart(el, {
    ...chartOption(),
    grid: { left: 12, right: 16, top: 32, bottom: 16, containLabel: true },
    legend: { top: 0, textStyle: { color: p.text, fontSize: 11 } },
    xAxis: axis({ type: "category", data: fHours, axisLabel: { ...AX_TEXT(), interval } }),
    yAxis: axis({ type: "value", min: 22, max: Math.ceil(maxT / 5) * 5, axisLabel: { ...AX_TEXT(), formatter: (v) => `${v}℃` } }),
    tooltip: glassTooltip({
      formatter: (params) => {
        if (!params || !params.length) return "";
        const idx = params[0].dataIndex;
        let html = ttHeader(fHours[idx], "电芯温升对比");
        html += ttRow("MILP 热约束", `${Number(milpT[idx]).toFixed(2)}℃`, p.discharge);
        if (econT && econT[idx] !== undefined) {
          html += ttRow("无热约束对照", `${Number(econT[idx]).toFixed(2)}℃`, p.temp);
        }
        return html;
      },
    }),
    series,
  });
}

/* ========== 图2：收益瀑布图（圆角微柱） ========== */
function chartWaterfall(el, wf, withText = false) {
  const p = chartPalette();
  const colors = [p.discharge, p.charge, p.temp, p.accent];
  const labels = [
    `+${wf.y[0].toFixed(0)}`,
    `+${wf.y[1].toFixed(0)}`,
    `-${Math.abs(wf.y[2]).toFixed(0)}`,
    `=${wf.total.toFixed(0)}`,
  ];
  const values = [...wf.y, wf.total];
  let acc = 0;
  const cols = values.map((v, i) => {
    let bottom, height;
    if (i < 3) { bottom = Math.min(acc, acc + v); height = Math.abs(v); acc += v; }
    else { bottom = Math.min(0, v); height = Math.abs(v); }
    return { bottom, height, color: colors[i] };
  });
  return mountChart(el, {
    ...chartOption(),
    grid: { left: 12, right: 12, top: withText ? 30 : 20, bottom: 12, containLabel: true },
    xAxis: axis({ type: "category", data: [...wf.x] }),
    yAxis: axis({ type: "value", name: withText ? "元" : "", nameTextStyle: { color: p.label3, fontSize: 10.5 } }),
    tooltip: glassTooltip({
      trigger: "item",
      formatter: (params) => ttHeader(wf.x[params.dataIndex], "日收益") + ttRow("金额", `${labels[params.dataIndex]} 元`, cols[params.dataIndex].color),
    }),
    series: [
      { type: "bar", stack: "w", barWidth: "46%", silent: true, tooltip: { show: false },
        data: cols.map((c) => ({ value: c.bottom, itemStyle: { color: "transparent" } })) },
      { type: "bar", stack: "w", barWidth: "46%",
        data: cols.map((c) => ({ value: c.height, itemStyle: { color: c.color, borderRadius: [5, 5, 5, 5] } })),
        label: withText ? { show: true, position: "top", color: p.title, fontSize: 10.5, formatter: (pr) => labels[pr.dataIndex] } : undefined },
    ],
  });
}

/* ========== 图4：调度页 Delta 对比图（全站统一：放=暖橙 / 充=青绿 / SOC=蓝） ========== */
function chartPowerSoc(el, d, prevNetPower = null) {
  const p = chartPalette();
  const s = d.series;
  const hours = fmtHours(s.hours);
  const curNet = s.discharge_power.map((dis, i) => Number((dis - (s.charge_power[i] || 0)).toFixed(1)));
  const baseline = Array.isArray(prevNetPower) && prevNetPower.length === curNet.length ? prevNetPower : null;
  const allVals = baseline ? curNet.concat(baseline) : curNet;
  const maxAbs = Math.max(500, ...allVals.map((v) => Math.abs(v)));
  const yLim = _niceSymLimit(maxAbs);
  const interval = _hourTickInterval(hours.length);

  const disGrad = new echarts.graphic.LinearGradient(0, 0, 0, 1, [
    { offset: 0, color: p.discharge }, { offset: 1, color: p.dischargeSoft },
  ]);
  const chgGrad = new echarts.graphic.LinearGradient(0, 0, 0, 1, [
    { offset: 0, color: p.chargeSoft }, { offset: 1, color: p.charge },
  ]);

  const series = [
    {
      name: "当前方案",
      type: "bar",
      barMaxWidth: 16,
      barWidth: hours.length > 36 ? "66%" : "52%",
      data: curNet.map((v) => ({
        value: v,
        itemStyle: v >= 0
          ? { color: disGrad, borderRadius: [4, 4, 0, 0] }
          : { color: chgGrad, borderRadius: [0, 0, 4, 4] },
      })),
      markLine: {
        silent: true, symbol: "none",
        lineStyle: { color: p.axis, width: 1 },
        label: { show: false },
        data: [{ yAxis: 0 }],
      },
    },
  ];
  if (baseline) {
    series.push({
      name: "上次基准",
      type: "line",
      data: baseline,
      smooth: 0.35,
      symbol: "circle",
      symbolSize: 6,
      showSymbol: false,
      lineStyle: { color: p.text, width: 1.8, type: [5, 4] },
      itemStyle: { color: p.text, borderColor: p.cardSolid, borderWidth: 2 },
    });
  } else {
    series.push({
      name: "SOC",
      type: "line",
      yAxisIndex: 1,
      data: s.soc,
      smooth: 0.42,
      symbol: "circle",
      symbolSize: 6,
      showSymbol: false,
      lineStyle: { color: p.accent, width: 2.3 },
      itemStyle: { color: p.accent, borderColor: p.cardSolid, borderWidth: 2 },
    });
  }

  return mountChart(el, {
    ...chartOption(),
    grid: { left: 12, right: 16, top: 20, bottom: 16, containLabel: true },
    xAxis: axis({ type: "category", data: hours, axisLabel: { ...AX_TEXT(), interval } }),
    yAxis: baseline ? axis({
      type: "value", min: -yLim, max: yLim, interval: yLim / 2,
      axisLabel: { ...AX_TEXT(), formatter: (v) => fmtPowerTick(v, yLim) },
    }) : [
      axis({
        type: "value", min: -yLim, max: yLim, interval: yLim / 2,
        axisLabel: { ...AX_TEXT(), formatter: (v) => fmtPowerTick(v, yLim) },
      }),
      axis({
        type: "value", min: 0, max: 100, interval: 50, splitLine: { show: false },
        axisLabel: { ...AX_TEXT(), formatter: (v) => `${v}%` },
      }),
    ],
    tooltip: glassTooltip({
      formatter: (params) => {
        if (!params || !params.length) return "";
        const idx = params[0].dataIndex;
        const cur = curNet[idx];
        let html = ttHeader(hours[idx], baseline ? "Delta 对比" : `¥${Number(s.price[idx]).toFixed(2)}/kWh`);
        html += ttRow("当前方案", `${cur >= 0 ? "+" : ""}${Math.round(cur)} kW`, cur >= 0 ? p.discharge : p.charge);
        if (baseline) {
          const prev = baseline[idx];
          const diff = cur - prev;
          html += ttRow("上次基准", `${prev >= 0 ? "+" : ""}${Math.round(prev)} kW`, p.text);
          html += ttRow("功率变化", `${diff >= 0 ? "+" : ""}${Math.round(diff)} kW`, diff >= 0 ? p.discharge : p.charge);
        } else {
          html += ttRow("电池 SOC", `${Number(s.soc[idx]).toFixed(1)}%`, p.accent);
        }
        return html;
      },
    }),
    series,
  });
}

/* 联动双图共享同一左边界（防裁切且 dx=0 像素级垂直对齐） */
function thermalGridLeft(d) {
  const s = (d && d.eng && d.eng.series) || {};
  const dis = s.discharge_power || [];
  const chg = s.charge_power || [];
  const net = dis.map((v, i) => Math.abs(v - (chg[i] || 0)));
  const yLim = _niceSymLimit(Math.max(500, ...net));
  const labels = [fmtPowerTick(-yLim, yLim), fmtPowerTick(-yLim / 2, yLim), "100°C"];
  return Math.max(68, ...labels.map((t) => t.length * 8 + 20));
}

/* ========== 图5：热管理电芯温度 vs 环境温度（ΔT 淡红温升阴影带 + 45°C 红线） ========== */
function chartTemp(el, d, scope) {
  const p = chartPalette();
  const hoursRaw = d.eng.series.hours;
  const mask = hoursRaw.map((h) => h >= scope[0] && h <= scope[1]);
  const pick = (arr) => arr.filter((_, i) => mask[i]);
  const fHours = fmtHours(pick(hoursRaw));
  const cell = pick(d.eng.series.battery_temp);
  const ambRaw = pick(d.eng.series.ambient_temp);
  const ambDraw = _movingSmooth(ambRaw);
  const yMax = Math.max(58, Math.ceil((Math.max(...cell, 55) + 3) / 5) * 5);
  const yMin = Math.min(20, Math.floor((Math.min(...ambRaw, 22) - 2) / 5) * 5);
  const interval = _hourTickInterval(fHours.length);

  const leftPad = thermalGridLeft(d);
  return mountChart(el, {
    ...chartOption(),
    grid: { left: leftPad, right: 48, top: 20, bottom: 26, containLabel: false },
    xAxis: axis({ type: "category", data: fHours, boundaryGap: true, axisLabel: { ...AX_TEXT(), interval } }),
    yAxis: axis({
      type: "value", min: yMin, max: yMax, splitNumber: 3,
      axisLabel: { ...AX_TEXT(), formatter: (v) => `${v}°C` },
    }),
    tooltip: glassTooltip({
      formatter: (params) => {
        if (!params || !params.length) return "";
        const idx = params[0].dataIndex;
        const dt = cell[idx] - ambRaw[idx];
        return ttHeader(fHours[idx], `ΔT ${dt >= 0 ? "+" : ""}${dt.toFixed(1)}°C`)
          + ttRow("电芯温度", `${Number(cell[idx]).toFixed(1)}°C`, p.temp)
          + ttRow("环境温度", `${Number(ambRaw[idx]).toFixed(1)}°C`, p.accent)
          + ttRow("距 45°C 余量", `${(45 - cell[idx]).toFixed(1)}°C`, cell[idx] >= 43.5 ? p.temp : p.charge);
      },
    }),
    series: [
      {
        name: "ΔT 温升带",
        type: "custom",
        silent: true,
        z: 1,
        tooltip: { show: false },
        renderItem: (_params, api) => {
          const posPts = [];
          for (let i = 0; i < cell.length; i++) posPts.push(api.coord([i, Math.max(cell[i], ambDraw[i])]));
          for (let i = ambDraw.length - 1; i >= 0; i--) posPts.push(api.coord([i, ambDraw[i]]));
          const negPts = [];
          for (let i = 0; i < cell.length; i++) negPts.push(api.coord([i, Math.min(cell[i], ambDraw[i])]));
          for (let i = ambDraw.length - 1; i >= 0; i--) negPts.push(api.coord([i, ambDraw[i]]));
          return {
            type: "group",
            children: [
              {
                type: "polygon",
                shape: { points: posPts },
                style: {
                  fill: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
                    { offset: 0, color: p.thermalSoft },
                    { offset: 1, color: p.thermalZero },
                  ]),
                },
              },
              {
                type: "polygon",
                shape: { points: negPts },
                style: { fill: State.theme === "dark" ? "rgba(10,132,255,0.22)" : "rgba(0,122,255,0.16)" },
              },
            ],
          };
        },
        data: [0],
      },
      {
        name: "环境温度",
        type: "line",
        data: ambDraw,
        smooth: 0.45,
        symbol: "circle",
        symbolSize: 6,
        showSymbol: false,
        z: 2,
        lineStyle: { color: p.accent, width: 2 },
        itemStyle: { color: p.accent, borderColor: p.cardSolid, borderWidth: 2 },
      },
      {
        name: "电芯温度",
        type: "line",
        data: cell,
        smooth: 0.45,
        symbol: "circle",
        symbolSize: 6,
        showSymbol: false,
        z: 3,
        lineStyle: { color: p.temp, width: 2.6, cap: "round" },
        itemStyle: { color: p.temp, borderColor: p.cardSolid, borderWidth: 2 },
        markLine: {
          silent: true, symbol: "none",
          data: [
            {
              yAxis: 45,
              lineStyle: { color: p.price, type: [4, 4], width: 1.3 },
              label: { position: "insideEndTop", color: p.warning, fontSize: 10.5, fontWeight: 600, formatter: "45°C MILP 降额硬约束" },
            },
            {
              yAxis: 55,
              lineStyle: { color: p.temp, type: "solid", width: 1.5 },
              label: { position: "insideEndTop", color: p.temp, fontSize: 10.5, fontWeight: 600, formatter: "55°C BMS 过温停机红线" },
            },
          ],
        },
      },
    ],
  });
}

/* ========== 图6：负荷预测 vs 实际（支持快捷缩放窗口） ========== */
function chartLoad(el, d, withPhysZone = false, seriesKey = "eng", zoomWindow = "all") {
  const p = chartPalette();
  const s = d[seriesKey] ? d[seriesKey].series : d.series;
  const fHours = fmtHours(s.hours);
  const interval = zoomWindow && zoomWindow !== "all" ? 3 : _hourTickInterval(fHours.length);
  const [zStart, zEnd] = zoomWindowBounds(s.hours || [], zoomWindow || "all");
  const series = [
    {
      name: "预测负荷", type: "line", data: s.load_forecast, smooth: 0.38, symbol: "none",
      lineStyle: { color: p.load, width: 2.2 }, itemStyle: { color: p.load },
      areaStyle: { color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
        { offset: 0, color: p.accentSoft }, { offset: 1, color: "rgba(0,122,255,0)" },
      ]) },
    },
  ];
  if (s.load_actual && !(seriesKey === "eng" && d.has_actual === false && s.load_actual.every((v, i) => v === s.load_forecast[i]))) {
    series.push({
      name: "实际负荷", type: "line", data: s.load_actual, smooth: 0.32, symbol: "none",
      lineStyle: { color: p.loadAct, width: 1.4, type: [4, 3] }, itemStyle: { color: p.loadAct },
    });
  }
  if (withPhysZone) {
    series[0].markArea = {
      silent: true,
      data: [[
        { xAxis: Math.min(10, s.hours.length - 1), itemStyle: { color: p.dischargeSoft }, label: { show: true, position: "insideTop", color: p.discharge, fontSize: 10, formatter: "传热学物理修正区域" } },
        { xAxis: Math.min(16, s.hours.length - 1) },
      ]],
    };
  }
  return mountChart(el, {
    ...chartOption(),
    grid: { left: 12, right: 14, top: 32, bottom: 12, containLabel: true },
    dataZoom: zoomWindow && zoomWindow !== "all"
      ? [{ type: "inside", xAxisIndex: 0, start: zStart, end: zEnd }]
      : undefined,
    legend: { top: 0, textStyle: { color: p.text, fontSize: 11 } },
    xAxis: axis({ type: "category", data: fHours, axisLabel: { ...AX_TEXT(), interval } }),
    yAxis: axis({ type: "value", name: "kW", nameTextStyle: { color: p.label3, fontSize: 10.5 } }),
    series,
  });
}

/* ========== 图7：同步功率与 SOC 曲线（与 chartTemp echarts.connect 联动） ========== */
function chartPowerDual(el, d, scope) {
  const p = chartPalette();
  const s = d.eng.series;
  const rng = scope || State.thermalScope || [0, 24];
  const mask = s.hours.map((h) => h >= rng[0] && h <= rng[1]);
  const pick = (arr) => arr.filter((_, i) => mask[i]);
  const fHours = fmtHours(pick(s.hours));
  const net = pick(s.discharge_power).map((dis, i) => Number((dis - (pick(s.charge_power)[i] || 0)).toFixed(1)));
  const soc = pick(s.soc);
  const maxAbs = Math.max(500, ...net.map((v) => Math.abs(v)));
  const yLim = _niceSymLimit(maxAbs);
  const interval = _hourTickInterval(fHours.length);

  const leftPad = thermalGridLeft(d);
  return mountChart(el, {
    ...chartOption(),
    grid: { left: leftPad, right: 48, top: 18, bottom: 26, containLabel: false },
    xAxis: axis({ type: "category", data: fHours, boundaryGap: true, axisLabel: { ...AX_TEXT(), interval } }),
    yAxis: [
      axis({
        type: "value", min: -yLim, max: yLim, interval: yLim / 2,
        axisLabel: { ...AX_TEXT(), formatter: (v) => fmtPowerTick(v, yLim) },
      }),
      axis({
        type: "value", min: 0, max: 100, interval: 50, splitLine: { show: false },
        axisLabel: { ...AX_TEXT(), formatter: (v) => `${v}%` },
      }),
    ],
    tooltip: glassTooltip({
      formatter: (params) => {
        if (!params || !params.length) return "";
        const idx = params[0].dataIndex;
        const v = net[idx];
        return ttHeader(fHours[idx], "功率 / SOC")
          + ttRow("调度功率", `${v >= 0 ? "放电 " : "充电 "}${Math.round(Math.abs(v))} kW`, v >= 0 ? p.discharge : p.charge)
          + ttRow("电池 SOC", `${Number(soc[idx]).toFixed(1)}%`, p.accent);
      },
    }),
    series: [
      {
        name: "充放电功率",
        type: "bar",
        barMaxWidth: 14,
        barWidth: fHours.length > 36 ? "66%" : "50%",
        data: net.map((v) => ({
          value: v,
          itemStyle: v >= 0
            ? { color: p.discharge, opacity: 0.82, borderRadius: [3.5, 3.5, 0, 0] }
            : { color: p.charge, opacity: 0.82, borderRadius: [0, 0, 3.5, 3.5] },
        })),
        markLine: { silent: true, symbol: "none", lineStyle: { color: p.axis, width: 1 }, label: { show: false }, data: [{ yAxis: 0 }] },
      },
      {
        name: "SOC",
        type: "line",
        yAxisIndex: 1,
        data: soc,
        smooth: 0.42,
        symbol: "circle",
        symbolSize: 6,
        showSymbol: false,
        lineStyle: { color: p.accent, width: 2.4 },
        itemStyle: { color: p.accent, borderColor: p.cardSolid, borderWidth: 2 },
      },
    ],
  });
}

/* ========== 图8：水平条形（特征重要性 / 衰减系数） ========== */
function chartHBar(el, names, values, opts = {}) {
  const p = chartPalette();
  const colors = opts.colors || names.map((_, i) => ({ color: p.discharge, opacity: 0.92 - i * 0.12 }));
  return mountChart(el, {
    ...chartOption(),
    grid: { left: 12, right: 40, top: opts.title ? 32 : 12, bottom: 12, containLabel: true },
    xAxis: axis({ type: "value", show: opts.showX !== false, max: opts.max, splitLine: { show: false }, axisLabel: { show: !!opts.showX, ...AX_TEXT() } }),
    yAxis: axis({ type: "category", data: names, inverse: true, axisLabel: { ...AX_TEXT(), fontSize: 11 } }),
    series: [{
      type: "bar",
      data: values.map((v, i) => ({
        value: v,
        itemStyle: typeof colors[i] === "string"
          ? { color: colors[i], borderRadius: [0, 5, 5, 0] }
          : { color: colors[i].color, opacity: colors[i].opacity, borderRadius: [0, 5, 5, 0] },
      })),
      barWidth: "52%",
      label: { show: true, position: "right", color: p.text, fontSize: 10.5, formatter: (pr) => opts.fmt ? opts.fmt(pr.value) : pr.value },
    }],
    tooltip: { show: false },
    title: opts.title ? { text: opts.title, left: 0, top: 0, textStyle: { color: p.title, fontSize: 13, fontWeight: 600 } } : undefined,
  });
}

/* ========== 图9：直方图（误差分布） ========== */
function chartHist(el, hist) {
  const p = chartPalette();
  return mountChart(el, {
    ...chartOption(),
    grid: { left: 12, right: 12, top: 28, bottom: 12, containLabel: true },
    xAxis: axis({ type: "category", data: hist.map((h) => h.mid), axisLabel: { ...AX_TEXT(), interval: 3 } }),
    yAxis: axis({ type: "value", name: "频次", nameTextStyle: { color: p.label3, fontSize: 10.5 } }),
    series: [{ type: "bar", data: hist.map((h) => h.count), barWidth: "82%", itemStyle: { color: p.charge, opacity: 0.85, borderRadius: [4, 4, 0, 0] } }],
    tooltip: glassTooltip({
      formatter: (params) => {
        const idx = params[0].dataIndex;
        return ttHeader(`误差 ${hist[idx].mid}%`, "") + ttRow("频次", String(hist[idx].count), p.charge);
      },
    }),
  });
}

/* ========== 图10：工作日/周末形态 ========== */
function chartProfile(el, prof) {
  const p = chartPalette();
  const interval = Math.max(0, Math.floor(prof.hours.length / 6) - 1);
  return mountChart(el, {
    ...chartOption(),
    grid: { left: 12, right: 14, top: 44, bottom: 12, containLabel: true },
    legend: { top: 0, textStyle: { color: p.text, fontSize: 11 } },
    xAxis: axis({ type: "category", data: prof.hours, axisLabel: { ...AX_TEXT(), interval } }),
    yAxis: axis({ type: "value", name: "kW", nameGap: 10, nameTextStyle: { color: p.label3, fontSize: 10.5 } }),
    series: [
      { name: "工作日", type: "line", data: prof.weekday, smooth: 0.4, symbol: "none", lineStyle: { color: p.discharge, width: 2 }, itemStyle: { color: p.discharge } },
      { name: "周末", type: "line", data: prof.weekend, smooth: 0.4, symbol: "none", lineStyle: { color: p.charge, width: 2 }, itemStyle: { color: p.charge } },
    ],
  });
}

/* ========== 图11：DR 时间轴（甘特） ========== */
function chartGantt(el, details) {
  const p = chartPalette();
  const items = details.map((d, i) => {
    const [sh, sm] = d.time.split("-")[0].split(":").map(Number);
    const [eh, em] = d.time.split("-")[1].split(":").map(Number);
    return {
      name: `DR#${i + 1} ${d.time}`, start: sh + sm / 60, end: eh + em / 60,
      accepted: d.accepted, target: d.target, actual: d.actual,
      rate: d.target > 0 ? Math.min(100, d.actual / d.target * 100) : 0,
    };
  });
  const xs = items.flatMap((i) => [i.start, i.end]);
  el.style.height = Math.max(190, items.length * 74 + 62) + "px";
  return mountChart(el, {
    ...chartOption(),
    grid: { left: 16, right: 56, top: 14, bottom: 30, containLabel: true },
    tooltip: glassTooltip({ trigger: "item" }),
    xAxis: axis({
      type: "value", min: Math.max(0, Math.floor(Math.min(...xs)) - 1),
      max: Math.min(24, Math.ceil(Math.max(...xs)) + 1), name: "时间(h)", nameGap: 10,
      nameTextStyle: { color: p.label3, fontSize: 10.5 },
    }),
    yAxis: axis({
      type: "category",
      data: items.map((i) => `{n|${i.name}}\n{s|目标${i.target}kW · 完成率${i.rate.toFixed(0)}%}`),
      inverse: true,
      axisLabel: {
        formatter: (v) => v,
        rich: {
          n: { color: p.title, fontSize: 11, fontWeight: 600, lineHeight: 16 },
          s: { color: p.text, fontSize: 9.5, lineHeight: 13 },
        },
      },
      splitLine: { show: false },
    }),
    series: [{
      type: "custom",
      renderItem: (params, api) => {
        const yIdx = api.value(0);
        const startVal = api.value(1);
        const endVal = api.value(2);
        const startCoord = api.coord([startVal, yIdx]);
        const endCoord = api.coord([endVal, yIdx]);
        const h = 22;
        const w = Math.max(4, endCoord[0] - startCoord[0]);
        const it = items[params.dataIndex];
        return {
          type: "rect",
          shape: { x: startCoord[0], y: startCoord[1] - h / 2, width: w, height: h, r: 7 },
          style: { fill: it.accepted ? p.discharge : p.temp, opacity: 0.9 },
        };
      },
      data: items.map((it, i) => [i, it.start, it.end]),
      tooltip: {
        formatter: (pr) => {
          const it = items[pr.dataIndex];
          return ttHeader(it.name, it.accepted ? "接受" : "拒绝")
            + ttRow("目标功率", `${it.target} kW`, p.label3)
            + ttRow("实际功率", `${it.actual} kW`, it.accepted ? p.discharge : p.temp)
            + ttRow("完成率", `${it.rate.toFixed(0)}%`, p.accent);
        },
      },
    }],
  });
}

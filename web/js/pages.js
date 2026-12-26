/* ================= 六大页面渲染器 ================= */
/* 依赖: api.js 的 State、$、esc、fmt 系列、toast、makeTabs + charts.js + app.js 的 App */

const TONE = { ok: "var(--success)", warning: "var(--warning)", danger: "var(--danger)", flat: "var(--text-2)" };

/* 引擎参数唯一来源：/api/bootstrap 的 engine_config，展示层禁止硬编码。
   后端未下发时（老版本后端 / 离线静态预览 / bootstrap 失败）一律显示 "—"，
   不再内联一份"看起来对"的副本——那是第二套口径，且没有任何测试守着它同步。
   历史：此处曾硬编码 { capacity_kj_k: 15000, resistance_k_w: 0.001,
   internal_resistance_mohm: 18, efficiency_pct: 95, temp_normal_max: 45,
   temp_safe_max: 55 }，与 src/utils/config.py 同值但无人守，而上一行的注释
   恰好写着"禁止硬编码"。 */
function engineCfg() {
  return (State.boot && State.boot.engine_config) || { thermal: {}, degradation: {}, price_periods: [] };
}

/* 读热参数并拼单位：缺失时给 "—"。用 "—" 而不是抄一份常数，
   是因为页面上的数字要么来自引擎、要么明说没有，不该有第三种来源。 */
function thermalVal(key, unit) {
  const v = (engineCfg().thermal || {})[key];
  return (v === undefined || v === null || v === "") ? "—" : `${v}${unit}`;
}

/* SOC 区间衰减系数：键序固定为低→高，与后端 degradation_coeff 同一张表。
   后端未下发时返回 null（而不是 0 或一份抄来的常数）——0 会被读成"这个区间不衰减"，
   与"没有数据"是完全不同的两句话。调用方负责把 null 显示成 "—"。 */
const SOC_BANDS = [
  { key: "0.0-0.2", label: "0-20%" },
  { key: "0.2-0.5", label: "20-50%" },
  { key: "0.5-0.8", label: "50-80%" },
  { key: "0.8-1.0", label: "80-100%" },
];
function socDegradationCoeffs() {
  const c = (engineCfg().degradation || {}).soc_coeff || {};
  return SOC_BANDS.map((b) => {
    const v = c[b.key];
    return (v === undefined || v === null || v === "") ? null : Number(v);
  });
}

/* ---------- 共享：顶部操作栏 ---------- */
function opBarHTML(withExport) {
  const dates = State.boot.dates;
  const sel = dates.includes(State.boot.selected_date) ? State.boot.selected_date
    : dates[Math.min(7, dates.length - 1)]; // 短数据集（<8 天）不再取到 undefined
  return `<div class="op-bar">
    <label>调度日期</label>
    <select id="op-date">${dates.map((d) => `<option ${d === sel ? "selected" : ""}>${esc(d)}</option>`).join("")}</select>
    <button class="btn btn-primary" id="op-run">${ico("play")} 运行调度</button>
    ${withExport ? `<span class="op-spacer"></span><a class="btn" id="op-export" download>${ico("download")} 导出调度结果CSV</a>` : `<span class="op-spacer"></span>`}
  </div>`;
}
/* 页内 subtab 切换逻辑收敛为单一辅助函数，并双向同步 URL hash ?tab= 参数（TS-14） */
function bindSubTabs(root) {
  const tabs = $$(".subtab", root);
  const panes = $$(".tabpane", root);
  const activate = (tabKey, syncUrl) => {
    const target = tabs.find((x) => x.dataset.t === tabKey) || tabs[0];
    if (!target) return;
    tabs.forEach((x) => x.classList.toggle("active", x === target));
    panes.forEach((p) => p.classList.toggle("active", p.dataset.t === target.dataset.t));
    if (syncUrl && State.page && target.dataset.t) {
      const isFirst = target === tabs[0];
      const nextHash = isFirst ? `#/${State.page}` : `#/${State.page}?tab=${encodeURIComponent(target.dataset.t)}`;
      if (location.hash !== nextHash) {
        history.replaceState(null, "", location.pathname + location.search + nextHash);
      }
      State.routeQuery = isFirst ? {} : { ...(State.routeQuery || {}), tab: target.dataset.t };
    }
    reflowCharts();
  };
  tabs.forEach((b) => b.addEventListener("click", () => activate(b.dataset.t, true)));
  if (State.routeQuery && State.routeQuery.tab) {
    activate(State.routeQuery.tab, false);
  }
}

function bindOpBar(root, withExport) {  $("#op-date", root).addEventListener("change", (e) => { State.boot.selected_date = e.target.value; });
  $("#op-run", root).addEventListener("click", () => App.runSolve());
  if (withExport) $("#op-export", root).addEventListener("click", async (e) => {
    e.preventDefault();
    // location.href 导航无法携带 JWT 头 → 401；改走带认证的 blob 下载
    const btn = e.currentTarget;
    if (State.solving) { toast("求解进行中，请等进度条完成后导出", "err"); return; }
    btn.disabled = true;
    try {
      await API.download("/api/export/schedule");
      toast("已导出调度结果 CSV", "ok");
    } catch (err) {
      toast("导出失败：" + err.message, "err");
    } finally { btn.disabled = false; }
  });
}

/* ---------- 共享：AI 决策解释（总览页） ---------- */
const AI_SOURCE_LABEL = { llm: `${ico("bot")} LLM 生成`, rule: `${ico("clipboard")} 规则模板`, none: `${ico("circle")} 未生成` };
function aiSourceLabel(source) {
  return AI_SOURCE_LABEL[source] || source || "—";
}
/* head 内部内容单独成函数：刷新解释时只需替换 innerHTML，
   保留 <button> 元素本身（其 click 监听器绑在元素上，替换 outerHTML 会丢失）。 */
function aiExpanderHeadInner(source) {
  return `${ico("cpu")} AI 决策解释 · ${aiSourceLabel(source)}（点击展开查看）` +
    `<span class="chev-inline">${ico("chevron")}</span>`;
}
/* 基本电费（容/需量电价）卡片。
   口径边界写死在这里：只报"当日调度峰值"与"整月负荷月峰"两个真实算得出的量，
   储能对**月**峰的影响需要整月逐日求解，看板不做"每天都是今天这条调度"的外推。 */
function demandCardHTML(dm) {
  if (!dm || !dm.available) return "";
  const MODE_CN = {
    capacity: "按变压器容量",
    contract: "按合同最大需量",
    actual: "按实际最大需量",
    none: "单一制（不收基本电费）",
  };
  const over = dm.over_band_kw > 0;
  const extra = over ? dm.over_band_kw * dm.price_demand * 2 : 0;
  const verdict = over
    ? `${ico("warn")} 月峰已超 105% 阈值 <b>${dm.over_band_kw.toFixed(0)} kW</b>，超额部分按双倍计收，`
      + `每月因此多交 <b>${fmtMoney(extra)}</b> 元`
    : `${ico("check")} 月峰距 105% 阈值还有 <b>${dm.headroom_kw.toFixed(0)} kW</b> 余量。`
      + `按发改办价格〔2016〕1583号，未超阈值时<b>按核定值收取</b>——`
      + `此时削峰省不下任何基本电费，需量收益为 0`;
  const rows = [["capacity", "容量制", dm.price_capacity + " 元/千伏安·月"],
                ["contract", "合同需量制", dm.price_demand + " 元/千瓦·月"],
                ["actual", "实际需量制", dm.price_demand + " 元/千瓦·月"]];
  return `
    <div class="section-title">基本电费（需量 / 容量电价）</div>
    <div class="grid grid-2">
      <div class="panel-card">
        <div style="overflow-x:auto;"><table class="dtable"><thead><tr>
          <th scope="col">计费方式</th><th class="r">单价</th><th class="r">月基本电费</th></tr></thead>
        <tbody>${rows.map(([k, name, unit]) => {
          const cur = k === dm.mode;
          return `<tr><td>${cur ? ico("play") + " " : ""}${esc(name)}${cur ? ' <span class="tag tag-ok">当前</span>' : ""}</td>`
            + `<td class="r">${unit}</td><td class="r">${fmtMoney(dm.bills[k])}</td></tr>`;
        }).join("")}</tbody></table></div>
        <div class="info-note" style="margin-top:12px;">${verdict}</div>
      </div>
      <div class="panel-card">
        <div class="metric-row"><span class="metric-label"><span class="term-tip" title="整月所有 15 分钟点里最大的电网侧取电功率，是基本电费的计费依据。">月最大需量（负荷侧）</span></span>
          <span class="metric-value">${dm.month_load_peak_kw.toFixed(0)} kW</span></div>
        <div class="metric-row"><span class="metric-label">合同核定值 / 105% 阈值</span>
          <span class="metric-value">${dm.contract_kw.toFixed(0)} / ${dm.band_kw.toFixed(0)} kW</span></div>
        <div class="metric-row"><span class="metric-label">受电变压器容量</span>
          <span class="metric-value">${dm.transformer_kva.toFixed(0)} kVA</span></div>
        <div class="metric-row"><span class="metric-label">当日峰值：无储能 → 本调度</span>
          <span class="metric-value" style="color:${dm.day_peak_schedule_kw > dm.day_peak_no_storage_kw ? "var(--warning)" : "var(--success)"};">${dm.day_peak_no_storage_kw.toFixed(0)} → ${dm.day_peak_schedule_kw.toFixed(0)} kW</span></div>
        <div class="info-note" style="margin-top:12px;">
          ${ico("ruler")} 当日峰值按 <b>${esc(dm.load_source)}</b> 计；只看电价的目标函数会在谷段尾部满功率充电、
          与早爬坡负荷叠加，把<b>日峰顶高</b>——这一行就是那个现象的实测值。
          月口径要整月逐日求解才成立，看命令行复盘：<span style="font-family:var(--font-mono, ui-monospace, Consolas, monospace);font-size:11.8px;">python -m src.utils.demand_charge --demand-cap 2500</span>。
          单价出处：广东省电网企业代理购电工商业用户电价表（惠州市，执行 2026 年 2 月）两部制 1–10 千伏栏。
        </div>
      </div>
    </div>`;
}

function aiExpanderHTML(exp) {
  return `<div class="ai-expander${exp.source === "llm" ? " open" : ""}" id="ai-exp">
    <!-- head 为 <button>（键盘可达，原生 Enter/Space 触发）；此前是 div 仅绑 click，键盘用户无法操作 -->
    <button type="button" class="head" aria-expanded="${exp.source === "llm"}">${aiExpanderHeadInner(exp.source)}</button>
    <div class="body">
      <div class="ai-text">${exp.text ? renderMarkdown(exp.text) : "调度图未生成解释（可能未启用解释层）。点击下方按钮即时生成。"}</div>
      <div style="margin-top:12px;display:flex;gap:10px;align-items:center;">
        <button class="btn btn-sm" id="btn-regen-exp">${ico("refresh")} 生成 / 刷新解释</button>
      </div>
    </div>
  </div>`;
}
function bindAiExpander(root) {
  const exp = $("#ai-exp", root);
  const head = $(".head", exp);
  head.addEventListener("click", () => {
    exp.classList.toggle("open");
    head.setAttribute("aria-expanded", exp.classList.contains("open"));
  });
  // 键盘可达：button 原生支持 Enter/Space，无需额外 keydown
  $("#btn-regen-exp", exp).addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true; btn.innerHTML = ico("cpu") + " 正在生成决策解释...";
    try {
      const r = await API.post("/api/explain");
      $(".ai-text", exp).textContent = r.text;
      // 同步刷新标题来源标签：服务端返回 source（"llm" | "rule" | "none"）。
      // 此前只替换正文，标签会停留在生成前的旧来源（如刚生成完仍显示「⚪ 未生成」）。
      if (r.source) {
        head.innerHTML = aiExpanderHeadInner(r.source);
        head.setAttribute("aria-expanded", String(r.source === "llm"));
        exp.classList.toggle("open", r.source === "llm");
      }
      toast("决策解释已生成", "ok");
    } catch (err) { toast(`解释层异常：${err.message}`, "err"); }
    btn.disabled = false; btn.innerHTML = ico("refresh") + " 生成 / 刷新解释";
  });
}

/* 动态计算苹果滑块填充轨道 */
function updateAppleRange(input) {
  if (!input) return;
  const min = Number(input.min);
  const max = Number(input.max);
  const val = Number(input.value);
  const pct = max > min ? ((val - min) / (max - min)) * 100 : 0;
  input.style.background = `linear-gradient(90deg, var(--accent) ${pct}%, var(--bg-grouped-hover) ${pct}%)`;
}

/* 从真实功率数组定位最有代表性的连续充电谷段与连续放电峰段（用于可点击 AI 决策要点高亮） */
function pickHighlightInsights(s) {
  const hours = s.hours || [];
  const chg = s.charge_power || [];
  const dis = s.discharge_power || [];
  const soc = s.soc || [];
  const bestSeg = (arr, isCharge) => {
    let bestStart = 0, bestEnd = 0, bestSum = -1;
    let curS = -1, curSum = 0;
    for (let i = 0; i < arr.length; i++) {
      const v = Number(arr[i] || 0);
      if (v > 10) {
        if (curS < 0) { curS = i; curSum = 0; }
        curSum += v;
        if (curSum > bestSum) { bestSum = curSum; bestStart = curS; bestEnd = i; }
      } else { curS = -1; curSum = 0; }
    }
    if (bestSum <= 0) {
      const idx = isCharge ? 2 : Math.min(15, Math.max(0, hours.length - 1));
      return { start: idx, end: Math.min(idx + 2, Math.max(0, hours.length - 1)), peakKw: 0, socVal: soc[idx] };
    }
    const peakKw = Math.max(...arr.slice(bestStart, bestEnd + 1));
    return { start: bestStart, end: bestEnd, peakKw: Math.round(peakKw), socVal: soc[bestEnd] };
  };
  return { chg: bestSeg(chg, true), dis: bestSeg(dis, false) };
}

/* ============================================================
   页面1 · 数据总览（Apple HIG 大留白 + 微可视化 KPI + 7:3 主区）
   ============================================================ */
function renderDashboard(root, d) {
  const k = d.kpis;
  const tempVal = Number(k.temp.value || 0);
  const tInfo = tempBadgeInfo(tempVal);
  const tempMargin = (45 - tempVal).toFixed(1);
  const tempPct = Math.min(100, Math.max(16, ((tempVal - 20) / 28) * 100));
  const arbShare = (d.waterfall && d.waterfall.y && d.waterfall.y[0] > 0)
    ? Math.min(100, Math.max(18, (d.waterfall.y[0] / (d.waterfall.y[0] + Math.max(0, d.waterfall.y[1]))) * 100))
    : 82;
  const wf = d.waterfall || { x: ["峰谷套利", "DR补贴", "衰减成本", "净收益"], y: [0, 0, 0], total: 0 };
  const wfMax = Math.max(1, Math.abs(wf.y[0]), Math.abs(wf.y[1]), Math.abs(wf.y[2]), Math.abs(wf.total));
  const wfPct = (v) => (Math.abs(Number(v || 0)) < 0.01 ? 0 : Math.max(3, Math.abs(v) / wfMax * 100));
  const hours = d.series.hours || [];
  const ins = pickHighlightInsights(d.series);
  const insList = [
    { key: "chg", tag: `${fmtHour(hours[ins.chg.start])} – ${fmtHour(hours[ins.chg.end])} · 谷段蓄能`,
      body: `峰值充电 ${ins.chg.peakKw} kW${Number.isFinite(ins.chg.socVal) ? `，末端 SOC 达 ${Number(ins.chg.socVal).toFixed(0)}%` : ""}，低电价时段高效蓄能。`,
      order: ins.chg.start },
    { key: "dis", tag: `${fmtHour(hours[ins.dis.start])} – ${fmtHour(hours[ins.dis.end])} · 峰段放电`,
      body: `峰值放电 ${ins.dis.peakKw} kW，电芯最高温度控制于 ${tempVal.toFixed(1)}°C（安全红线 45°C）。`,
      order: ins.dis.start },
  ].sort((a, b) => a.order - b.order);
  const p = (State.boot && State.boot.params) || {};
  const ratedKw = p.rated_power ? `${Math.round(p.rated_power)} kW` : "1 MW";
  const dates = (State.boot && State.boot.dates) || [];
  const selDate = dates.includes(State.boot.selected_date) ? State.boot.selected_date : (dates[0] || "");
  let activeInsight = null;

  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1 class="large-title">数据总览</h1>
      </div>
      <div class="page-header-actions">
        <select id="op-date" aria-label="选择调度日期" style="background:var(--bg-grouped);color:var(--label-1);border:none;border-radius:999px;padding:7.5px 14px;font-size:12.5px;font-weight:500;">
          ${dates.map((dt) => `<option ${dt === selDate ? "selected" : ""}>${esc(dt)}</option>`).join("")}
        </select>
        <a class="pill-btn subtle" id="op-export" download>${ico("download")}<span>导出 CSV</span></a>
        <button class="pill-btn primary" id="op-run" type="button">${ico("refresh")}<span>重新生成 24h 方案</span></button>
      </div>
    </div>

    ${(d.alerts && d.alerts.length) ? `
      <div style="margin-bottom:18px;display:flex;flex-direction:column;gap:8px;">
        ${d.alerts.map((a) => `<div style="padding:11px 16px;border-radius:14px;background:var(--discharge-soft);color:var(--label-1);font-size:13px;line-height:1.55;">${ico("warn")} ${esc(a)}</div>`).join("")}
      </div>` : ""}

    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label"><span>日净收益</span><span class="status-pill safe"><span class="status-dot"></span>最优解</span></div>
        <div class="kpi-main-row">
          <div class="kpi-value num">${fmtMoney(k.net.value)}</div>
          <svg class="kpi-spark" viewBox="0 0 68 28" aria-hidden="true">
            <path d="M2 24 C 12 23, 18 19, 26 17 C 34 15, 42 9, 52 7 C 58 6, 62 4, 66 2" fill="none" stroke="var(--charge)" stroke-width="2.2" stroke-linecap="round"/>
            <circle cx="66" cy="2" r="3" fill="var(--charge)"/>
          </svg>
        </div>
        <div class="kpi-delta num"><span>较基准策略</span><span class="${k.net.delta >= 0 ? "delta-pos" : "delta-neg"}">${k.net.delta >= 0 ? "+" : ""}${k.net.delta.toFixed(1)}%</span></div>
      </div>

      <div class="kpi-card">
        <div class="kpi-label"><span>峰谷套利</span><span class="num" style="font-size:11.5px;color:var(--label-3)">主力收益</span></div>
        <div class="kpi-main-row">
          <div class="kpi-value num">${fmtMoney(k.arb.value)}</div>
        </div>
        <div class="kpi-bar-mini"><div class="kpi-bar-fill" style="width:${arbShare.toFixed(1)}%;background:linear-gradient(90deg,var(--accent),var(--charge))"></div></div>
        <div class="kpi-delta num"><span>较基准策略</span><span class="${k.arb.delta >= 0 ? "delta-pos" : "delta-neg"}">${k.arb.delta >= 0 ? "+" : ""}${k.arb.delta.toFixed(1)}%</span></div>
      </div>

      <div class="kpi-card">
        <div class="kpi-label"><span>最高电芯温度</span><span class="status-pill ${tInfo.pill}">${tInfo.label}</span></div>
        <div class="kpi-main-row">
          <div class="kpi-value num">${tempVal.toFixed(1)}<span class="kpi-unit">°C</span></div>
        </div>
        <div class="kpi-bar-mini"><div class="kpi-bar-fill" style="width:${tempPct.toFixed(1)}%;background:${tInfo.bar}"></div></div>
        <div class="kpi-delta num"><span>距 45°C 安全红线</span><span class="${tInfo.cls}">${tempVal >= 45 ? `超限 ${Math.abs(Number(tempMargin))}°C` : `余量 ${tempMargin}°C`}</span></div>
      </div>

      <div class="kpi-card">
        <div class="kpi-label"><span class="term-tip" title="等效循环（EFC）：将不同倍率、深度的充放电折算为一次 100% 满充放的完整循环次数。">等效循环</span><span class="num" style="font-size:11.5px;color:var(--label-3)">日预算 2 次</span></div>
        <div class="kpi-main-row">
          <div class="kpi-value num">${k.cycles.value.toFixed(3)}<span class="kpi-unit">次</span></div>
        </div>
        <div class="kpi-bar-mini"><div class="kpi-bar-fill" style="width:${Math.min(100, Math.max(8, k.cycles.value / 2 * 100)).toFixed(1)}%;background:var(--discharge)"></div></div>
        <div class="kpi-delta num"><span>当日衰减折算</span><span class="delta-neg">-${fmtMoney(Math.abs(k.cycles.deg))}</span></div>
      </div>
    </div>

    <div class="split-7-3">
      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">24 小时峰谷电价与充放电调度</div>
          </div>
          <div class="legend-row">
            <span class="legend-item"><span class="legend-dot" style="background:var(--charge)"></span>谷段充电</span>
            <span class="legend-item"><span class="legend-dot" style="background:var(--discharge)"></span>峰段放电</span>
            <span class="legend-item"><span class="legend-dot" style="background:var(--accent)"></span>SOC (%)</span>
          </div>
        </div>
        <div class="chart" id="ov-sched24" style="height:352px;"></div>
      </div>

      <div class="stack">
        <div class="card">
          <div class="card-head" style="margin-bottom:10px;">
            <div>
              <div class="card-title">收益构成拆解</div>
            </div>
          </div>
          <div class="wf-row"><span>${esc(wf.x[0] || "峰谷套利")}</span><div class="wf-bar-track"><div class="wf-bar-fill" style="width:${wfPct(wf.y[0]).toFixed(1)}%;background:linear-gradient(90deg,var(--charge),var(--charge-light))"></div></div><span class="num" style="text-align:right;font-weight:600">+${fmtMoney(Math.abs(wf.y[0]))}</span></div>
          <div class="wf-row"><span>${esc(wf.x[1] || "DR 补贴")}</span><div class="wf-bar-track"><div class="wf-bar-fill" style="width:${wfPct(wf.y[1]).toFixed(1)}%;background:var(--accent)"></div></div><span class="num" style="text-align:right;font-weight:600">${Math.abs(wf.y[1]) < 0.01 ? fmtMoney(0) : "+" + fmtMoney(Math.abs(wf.y[1]))}</span></div>
          <div class="wf-row"><span>${esc(wf.x[2] || "衰减成本")}</span><div class="wf-bar-track"><div class="wf-bar-fill" style="width:${wfPct(wf.y[2]).toFixed(1)}%;background:var(--thermal)"></div></div><span class="num" style="text-align:right;color:var(--energy-thermal)">-${fmtMoney(Math.abs(wf.y[2]))}</span></div>
          <div class="wf-row" style="border-top:1px solid var(--hairline);margin-top:4px;padding-top:10px;"><strong>${esc(wf.x[3] || "日净收益")}</strong><div class="wf-bar-track"><div class="wf-bar-fill" style="width:${wfPct(wf.total).toFixed(1)}%;background:var(--accent)"></div></div><strong class="num" style="text-align:right;color:var(--accent-text)">${fmtMoney(wf.total)}</strong></div>
        </div>

        <div class="card">
          <div class="card-head" style="margin-bottom:10px;">
            <div>
              <div class="card-title">AI 决策要点</div>
            </div>
          </div>
          <div class="insight-list">
            ${insList.map((it) => `
              <button class="insight-item" data-ins="${it.key}" type="button">
                <div class="insight-tag num">${esc(it.tag)}</div>
                <div>${esc(it.body)}</div>
              </button>`).join("")}
          </div>
        </div>
      </div>
    </div>

    <div style="margin-top:20px;">${aiExpanderHTML(d.explanation)}</div>

    <div class="section-title">策略收益对比</div>
    <div class="grid grid-2" id="ov-row">
      <div class="chart-card"><div class="chart-title">日收益瀑布（元）</div><div class="chart" id="ov-waterfall" style="height:244px;"></div></div>
      <div class="panel-card">
        <div style="overflow-x:auto;"><table class="dtable"><thead><tr><th scope="col">指标</th><th class="r">基准策略</th><th class="r">优化策略</th><th class="r">变化</th></tr></thead>
        <tbody>${d.comp_rows.map((r) => {
          let impHtml;
          if (r.status === "flat") impHtml = `<span class="val-flat">— 持平</span>`;
          else if (r.name === "套利收益" || r.name === "净收益") {
            const up = r.imp > 0;
            impHtml = `<span class="${up ? "val-good-rev" : "val-bad"}">${up ? "↑" : "↓"} ${Math.abs(r.imp).toFixed(1)}%</span>`;
          } else {
            impHtml = r.imp > 0
              ? `<span class="val-bad">↑ 增幅 ${Math.abs(r.imp).toFixed(1)}%</span>`
              : `<span class="val-good-cut">↓ ${Math.abs(r.imp).toFixed(1)}%</span>`;
          }
          return `<tr><td>${esc(r.name)}</td><td class="r">${r.base}</td><td class="r">${r.opt}</td><td class="r">${impHtml}</td></tr>`;
        }).join("")}</tbody></table></div>
        <div class="info-note" style="margin-top:12px;">${ico("trend")} <b>年化估算</b>：套利 ${d.annual.arb} 万 + DR ${d.annual.dr} 万（按 50 天/年） − 衰减 ${d.annual.deg} 万 = <b>净收益 ${d.annual.net} 万元/年</b></div>
      </div>
    </div>

    ${demandCardHTML(d.demand)}
  `;
  bindOpBar(root, true);
  bindAiExpander(root);
  chartWaterfall($("#ov-waterfall", root), d.waterfall);
  const schedEl = $("#ov-sched24", root);
  let mainInst = chartSched24(schedEl, d, null);
  $$(".insight-item", root).forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.ins;
      if (activeInsight === key) {
        activeInsight = null;
        $$(".insight-item", root).forEach((b) => b.classList.remove("active"));
      } else {
        activeInsight = key;
        $$(".insight-item", root).forEach((b) => b.classList.toggle("active", b === btn));
      }
      if (mainInst) {
        State.charts = State.charts.filter((c) => c !== mainInst);
        unmountChart(mainInst);
      }
      const range = activeInsight ? [ins[activeInsight].start, ins[activeInsight].end] : null;
      mainInst = chartSched24(schedEl, d, range);
    });
  });
}

/* ============================================================
   页面2 · 充放电调度（macOS 预设 + Apple 滑块 + 物理 Switch + Delta 对比）
   ============================================================ */
function renderScheduling(root, d) {
  const k = d.kpis;
  const p = (State.boot && State.boot.params) || {};
  const includeThermal = p.include_thermal !== false;
  const includeDeg = p.include_degradation !== false;
  const useMl = p.use_ml_forecast !== false;
  const enableDr = p.enable_dr !== false;
  const prev = State.prevSched || null;
  const hasPrev = Boolean(prev && Array.isArray(prev.netPower) && prev.netPower.length === d.series.hours.length);
  const curNet = d.compare.opt.net_revenue_yuan !== undefined ? d.compare.opt.net_revenue_yuan
    : (d.compare.opt.arbitrage_revenue_yuan + (d.compare.opt.dr_subsidy_yuan || 0));
  const curTemp = Number(d.compare.opt.max_battery_temp_c || 0);
  const showDelta = Boolean(State.showDeltaBanner && hasPrev);
  const dNet = (hasPrev && prev.netVal !== null && prev.netVal !== undefined) ? curNet - prev.netVal : null;
  const dTemp = (hasPrev && prev.maxTemp !== null && prev.maxTemp !== undefined) ? curTemp - prev.maxTemp : null;
  const pMaxBound = Math.max(1200, Math.ceil(Math.max(k.rated_power, p.rated_power || 1000) * 1.4 / 100) * 100);

  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1 class="large-title">充放电调度</h1>
      </div>
      <div class="page-header-actions">
        <button class="pill-btn subtle" id="btn-reopt" type="button">${ico("refresh")}<span>重新优化</span></button>
        <a class="pill-btn subtle" id="btn-export-plan" download>${ico("download")}<span>导出计划</span></a>
      </div>
    </div>

    <div class="split-3-7">
      <div class="card">
        <div class="card-head" style="margin-bottom:12px;">
          <div>
            <div class="card-title">物理与安全约束</div>
          </div>
        </div>

        <div class="preset-row" role="group" aria-label="策略预设">
          <button class="preset-btn ${State.schedPreset === "cool" || State.schedPreset === "max" ? "" : "active"}" data-preset="balanced" type="button">经济均衡</button>
          <button class="preset-btn ${State.schedPreset === "cool" ? "active" : ""}" data-preset="cool" type="button">高温保守</button>
          <button class="preset-btn ${State.schedPreset === "max" ? "active" : ""}" data-preset="max" type="button">极限套利</button>
        </div>

        <div class="control-group">
          <div class="control-row"><label for="sp-socmin">SOC 下限</label><span class="control-val num" id="v-socmin">${d.soc_range[0]}%</span></div>
          <input class="apple-range" type="range" id="sp-socmin" aria-label="SOC 下限" min="5" max="40" value="${d.soc_range[0]}" />
        </div>

        <div class="control-group">
          <div class="control-row"><label for="sp-socmax">SOC 上限</label><span class="control-val num" id="v-socmax">${d.soc_range[1]}%</span></div>
          <input class="apple-range" type="range" id="sp-socmax" aria-label="SOC 上限" min="65" max="100" value="${d.soc_range[1]}" />
        </div>

        <div class="control-group">
          <div class="control-row"><label for="sp-power">最大充放功率</label><span class="control-val num" id="v-power">${k.rated_power} kW</span></div>
          <input class="apple-range" type="range" id="sp-power" aria-label="最大充放功率" min="500" max="${pMaxBound}" step="50" value="${k.rated_power}" />
        </div>

        <div class="control-group" style="border-bottom:none;padding-bottom:6px;">
          <div class="control-row" style="margin-bottom:8px;">
            <div>
              <div style="font-weight:500;">启用 RC 热安全约束</div>
              <div style="font-size:12px;color:var(--label-2);">45°C 上限 · 防止高温衰减</div>
            </div>
            <button class="apple-switch ${includeThermal ? "on" : ""}" id="sp-thermal" type="button" role="switch" aria-checked="${includeThermal}" aria-label="启用 RC 热安全约束"></button>
          </div>
          <div class="sched-flags">
            <label class="check"><input type="checkbox" id="sp-deg" ${includeDeg ? "checked" : ""}>寿命衰减成本</label>
            <label class="check"><input type="checkbox" id="sp-ml" ${useMl ? "checked" : ""}>XGBoost 预测</label>
            <label class="check"><input type="checkbox" id="sp-dr" ${enableDr ? "checked" : ""}>需求响应</label>
          </div>
        </div>

        <div style="margin-top:12px;display:flex;gap:8px;align-items:center;">
          <button class="pill-btn primary" id="sp-apply" type="button" style="flex:1;justify-content:center;">应用并重算</button>
          <button class="pill-btn subtle" id="sp-save-default" type="button" title="保存当前参数为默认配置">${ico("save")}<span>设为默认</span></button>
          <button class="icon-btn" id="sp-reset-default" type="button" title="恢复默认配置" aria-label="恢复默认配置">${ico("refresh")}</button>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">${hasPrev ? "优化方案 vs 上次方案" : "24 小时充放电计划与 SOC 轨迹"}</div>
          </div>
          <div class="legend-row">
            <span class="legend-item"><span class="legend-dot" style="background:var(--discharge)"></span>当前放电</span>
            <span class="legend-item"><span class="legend-dot" style="background:var(--charge)"></span>当前充电</span>
            ${hasPrev
              ? `<span class="legend-item"><span class="legend-dash"></span>上次基准</span>`
              : `<span class="legend-item"><span class="legend-dot" style="background:var(--accent)"></span>SOC (%)</span>`}
          </div>
        </div>

        <div class="delta-banner ${showDelta ? "show" : ""}${dNet !== null && dNet < 0 ? " warn" : ""}" id="sched-delta-banner">
          <span class="num">${showDelta
            ? `已重算：${dNet !== null ? `净收益变化 ${dNet > 0 ? "+" : ""}${fmtMoney(dNet)} · ` : ""}最高电芯温度 ${curTemp.toFixed(1)}°C${dTemp !== null ? `（${dTemp > 0 ? "+" : ""}${dTemp.toFixed(1)}°C）` : ""}`
            : ""}</span>
          <span class="status-pill ${dNet !== null && dNet < 0 ? "warn" : "safe"}">求解已完成</span>
        </div>

        <div class="chart" id="sc-main" style="height:348px;"></div>
      </div>
    </div>

    <div class="kpi-grid" style="margin-top:20px;">
      <div class="kpi-card"><div class="kpi-label">日套利收益</div><div class="kpi-value num">${fmtMoney(k.arb)}</div></div>
      <div class="kpi-card"><div class="kpi-label">充电量</div><div class="kpi-value num" style="color:var(--energy-charge);">${fmtNum(k.charge)}<span class="kpi-unit">kWh</span></div><div class="kpi-sub num">额定功率 ${k.rated_power} kW</div></div>
      <div class="kpi-card"><div class="kpi-label">放电量</div><div class="kpi-value num" style="color:var(--energy-discharge);">${fmtNum(k.discharge)}<span class="kpi-unit">kWh</span></div><div class="kpi-sub num">峰值功率 ${k.peak_discharge.toFixed(0)} kW</div></div>
      <div class="kpi-card"><div class="kpi-label">往返效率</div><div class="kpi-value num">${k.rt_eff.toFixed(1)}<span class="kpi-unit">%</span></div><div class="kpi-sub num" title="放电=${k.discharge.toFixed(0)}kWh, 有效充电=${k.effective_charge.toFixed(0)}kWh(含初始储能释放${k.released.toFixed(0)}kWh)">含初始储能释放 ${k.released.toFixed(0)} kWh</div></div>
    </div>

    <div class="kpi-grid price-4" style="margin-top:6px;">
      ${d.price_cards.map((c) => `
      <div class="price-card">
        <div class="top"><span class="tag2" style="color:${TONE[c.tone]};">${c.tag}</span><span class="rng">${c.range}</span></div>
        <div class="pv num">${c.price}<small> 元/kWh</small></div>
      </div>`).join("")}
    </div>

    <div class="section-title">策略对比</div>
    ${d.compare.opt.time_limit_hit ? `<div class="panel-card" style="margin-bottom:12px;">
        <div class="metric-row"><span class="metric-label">${ico("warn")} 求解状态</span>
        <span class="metric-value" style="color:var(--energy-discharge);">次优解（${esc(d.compare.opt.solver_status)} · gap ${d.compare.opt.mip_gap_pct}%）</span></div>
      </div>` : ""}
    <div class="vs-grid">
      <div class="panel-card panel-hl">
        <div class="panel-title" style="color:var(--accent-text);">${ico("check")} 优化策略（本系统）</div>
        <div class="metric-row"><span class="metric-label">套利收益</span><span class="metric-value" style="color:var(--accent-text);">${fmtMoney(d.compare.opt.arbitrage_revenue_yuan)}</span></div>
        <div class="metric-row"><span class="metric-label">最高温度</span><span class="metric-value">${d.compare.opt.max_battery_temp_c.toFixed(1)}°C</span></div>
        <div class="metric-row"><span class="metric-label">等效循环</span><span class="metric-value">${d.compare.opt.equivalent_cycles.toFixed(3)}</span></div>
        <div class="metric-row"><span class="metric-label">DR 补贴</span><span class="metric-value">${fmtMoney(d.compare.opt.dr_subsidy_yuan)}</span></div>
      </div>
      <div class="vs-arrow"><div class="arr">→</div><div class="pct">+${d.compare.arb_imp.toFixed(1)}%</div><div class="lbl">套利增幅</div></div>
      <div class="panel-card">
        <div class="panel-title" style="color:var(--label-2);">${ico("lineDown")} 基准策略（低谷充满高峰放完）</div>
        <div class="metric-row"><span class="metric-label">套利收益</span><span class="metric-value">${fmtMoney(d.compare.base.arbitrage_revenue_yuan)}</span></div>
        <div class="metric-row"><span class="metric-label">最高温度</span><span class="metric-value" style="${d.compare.base.max_battery_temp_c >= ((engineCfg().thermal && engineCfg().thermal.temp_normal_max) || 45) ? "color:var(--energy-thermal);" : ""}">${d.compare.base.max_battery_temp_c.toFixed(1)}°C</span></div>
        <div class="metric-row"><span class="metric-label">等效循环</span><span class="metric-value">${d.compare.base.equivalent_cycles.toFixed(3)}</span></div>
        <div class="metric-row"><span class="metric-label">DR 补贴</span><span class="metric-value">—</span></div>
      </div>
    </div>

    <div class="section-title">${ico("sun")} 光储充协同与可平移负荷</div>
    <div class="panel-card" id="v30-mg-card">
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:12.5px;">
        <label>光伏装机 (kWp) <input id="v30-pv-kwp" type="number" min="0" max="10000" step="100" value="800" class="input" style="width:92px;margin-left:4px;"></label>
        <label>EV 超充 (kWh) <input id="v30-ev-kwh" type="number" min="0" max="10000" step="100" value="600" class="input" style="width:92px;margin-left:4px;"></label>
        <label>窗口(h) <input id="v30-ev-win" type="text" value="8-20" class="input" style="width:72px;margin-left:4px;"></label>
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" id="v30-mg-export"> 允许上网</label>
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" id="v30-mg-xfmr" checked> 变压器动态扩容</label>
        <button class="btn btn-sm" id="v30-mg-run">${ico("play")} 运行光储充联合优化</button>
        <span id="v30-mg-badge" class="status-tag st-ok" style="display:none;"></span>
      </div>
      <div id="v30-mg-out" style="margin-top:10px;font-size:12.5px;color:var(--label-2);"></div>
      <div id="v30-mg-chart" style="width:100%;height:260px;margin-top:10px;display:none;"></div>
    </div>

    <div class="section-title">${ico("bars")} 收益叠加与碳感知 Pareto</div>
    <div class="panel-card" id="v32-mkt-card">
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:12.5px;">
        <label for="v32-reg">调频报价(元/kW·h) <input id="v32-reg" aria-label="调频报价" type="number" min="0" max="5" step="0.02" value="0.12" class="input" style="width:76px;margin-left:4px;"></label>
        <span style="display:inline-flex;align-items:center;gap:4px;"><label for="v32-up">上备用</label><input id="v32-up" aria-label="上备用报价" type="number" min="0" max="5" step="0.02" value="0.06" class="input" style="width:66px;"> / <label for="v32-dn">下备用</label><input id="v32-dn" aria-label="下备用报价" type="number" min="0" max="5" step="0.02" value="0.04" class="input" style="width:66px;"></span>
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" id="v32-c-on"> 计入碳价(0.5元/kg)</label>
        <button class="btn btn-sm" id="v32-stack-run">${ico("play")} 运行收益叠加</button>
        <button class="btn btn-sm" id="v32-pareto-run">${ico("trend")} 计算碳排 Pareto</button>
        <span id="v32-mkt-badge" class="status-tag st-ok" style="display:none;"></span>
      </div>
      <div id="v32-mkt-out" style="margin-top:10px;font-size:12.5px;color:var(--label-2);">
        同一凸 LP 内耦合能量套利、二次调频与上/下旋转备用的功率与 SOC 余量（0 新增二进制），支持成本–碳排双目标前沿。
      </div>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,260px),1fr));gap:12px;margin-top:10px;">
        <div id="v32-stack-chart" style="width:100%;height:230px;display:none;"></div>
        <div id="v32-pareto-chart" style="width:100%;height:230px;display:none;"></div>
      </div>
    </div>
  `;
  $("#btn-reopt", root).addEventListener("click", () => App.runSolve({ force: true }));
  $("#btn-export-plan", root).addEventListener("click", async (e) => {
    e.preventDefault();
    const btn = e.currentTarget;
    if (State.solving) { toast("求解进行中，请等进度条完成后导出", "err"); return; }
    btn.disabled = true;
    try {
      await API.download("/api/export/plan");
      toast("已导出调度计划 CSV", "ok");
    } catch (err) {
      toast("导出失败：" + err.message, "err");
    } finally { btn.disabled = false; }
  });

  const rngMin = $("#sp-socmin", root);
  const rngMax = $("#sp-socmax", root);
  const rngPow = $("#sp-power", root);
  const swTherm = $("#sp-thermal", root);
  let thermalEnabled = includeThermal;
  [rngMin, rngMax, rngPow].forEach(updateAppleRange);

  rngMin.addEventListener("input", () => {
    $("#v-socmin", root).textContent = `${rngMin.value}%`;
    updateAppleRange(rngMin);
    App.syncSidebarTelemetry({ socRange: [Number(rngMin.value), Number(rngMax.value)] });
  });
  rngMax.addEventListener("input", () => {
    $("#v-socmax", root).textContent = `${rngMax.value}%`;
    updateAppleRange(rngMax);
    App.syncSidebarTelemetry({ socRange: [Number(rngMin.value), Number(rngMax.value)] });
  });
  rngPow.addEventListener("input", () => {
    $("#v-power", root).textContent = `${rngPow.value} kW`;
    updateAppleRange(rngPow);
  });
  swTherm.addEventListener("click", () => {
    thermalEnabled = !thermalEnabled;
    swTherm.classList.toggle("on", thermalEnabled);
    swTherm.setAttribute("aria-checked", String(thermalEnabled));
  });

  const collectSchedPayload = () => {
    const sMin = Number(rngMin.value);
    const sMax = Number(rngMax.value);
    if (sMin >= sMax) { toast("SOC 下限必须小于上限", "err"); return null; }
    return {
      soc_min: sMin,
      soc_max: sMax,
      rated_power: Number(rngPow.value),
      include_thermal: thermalEnabled,
      include_degradation: $("#sp-deg", root).checked,
      use_ml_forecast: $("#sp-ml", root).checked,
      enable_dr: $("#sp-dr", root).checked,
      clear_cache: true,
    };
  };
  const applyParamsAndSolve = async () => {
    const payload = collectSchedPayload();
    if (!payload) return;
    const bar = $("#solve-bar");
    if (bar) bar.style.width = "22%";
    try {
      await API.post("/api/params", payload);
      State.boot.params = { ...(State.boot.params || {}), ...payload };
      App.syncSidebarTelemetry({ socRange: [payload.soc_min, payload.soc_max] });
      toast("参数已应用，正在更新调度方案…");
      App.runSolve({ force: true });
    } catch (e) {
      if (bar) bar.style.width = "0%";
      toast("参数更新失败：" + e.message, "err");
    }
  };
  $("#sp-apply", root).addEventListener("click", applyParamsAndSolve);
  $("#sp-save-default", root).addEventListener("click", async () => {
    const payload = collectSchedPayload();
    if (!payload) return;
    try {
      await API.post("/api/params", payload);
      State.boot.params = { ...(State.boot.params || {}), ...payload };
      const r = await API.post("/api/settings/save");
      toast(r.msg || "已设为默认配置", "ok");
    } catch (e) {
      toast("保存默认配置失败：" + e.message, "err");
    }
  });
  $("#sp-reset-default", root).addEventListener("click", async () => {
    try {
      const r = await API.post("/api/settings/reset");
      State.boot.params = r.params;
      App.syncSidebarTelemetry({ socRange: [r.params.soc_min, r.params.soc_max] });
      toast("已恢复默认配置", "ok");
      App.renderPage("scheduling", true);
    } catch (e) {
      toast("恢复默认失败：" + e.message, "err");
    }
  });

  const PRESETS = {
    balanced: { socMin: 10, socMax: 90, power: 1000, thermal: true },
    cool: { socMin: 15, socMax: 85, power: 700, thermal: true },
    max: { socMin: 5, socMax: 96, power: 1200, thermal: false },
  };
  $$(".preset-btn", root).forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.preset;
      const pr = PRESETS[key];
      if (!pr) return;
      State.schedPreset = key;
      $$(".preset-btn", root).forEach((b) => b.classList.toggle("active", b === btn));
      rngMin.value = pr.socMin; rngMax.value = pr.socMax; rngPow.value = pr.power;
      thermalEnabled = pr.thermal;
      $("#v-socmin", root).textContent = `${pr.socMin}%`;
      $("#v-socmax", root).textContent = `${pr.socMax}%`;
      $("#v-power", root).textContent = `${pr.power} kW`;
      swTherm.classList.toggle("on", thermalEnabled);
      swTherm.setAttribute("aria-checked", String(thermalEnabled));
      [rngMin, rngMax, rngPow].forEach(updateAppleRange);
      applyParamsAndSolve();
    });
  });

  chartPowerSoc($("#sc-main", root), d, hasPrev ? prev.netPower : null);
  const mgBtn = $("#v30-mg-run", root);
  if (mgBtn) mgBtn.addEventListener("click", async () => {
    const out = $("#v30-mg-out", root);
    const badge = $("#v30-mg-badge", root);
    const chartEl = $("#v30-mg-chart", root);
    const evKwh = Math.max(0, Number($("#v30-ev-kwh", root).value) || 0);
    const winParts = String($("#v30-ev-win", root).value || "8-20").split("-");
    const sh = Math.max(0, Math.min(23, Number(winParts[0]) || 8));
    const eh = Math.max(sh + 1, Math.min(24, Number(winParts[1]) || 20));
    mgBtn.disabled = true;
    out.textContent = "正在执行光储充联合优化…";
    try {
      const r = await API.post("/api/microgrid/simulate", {
        pv_capacity_kwp: Math.max(0, Number($("#v30-pv-kwp", root).value) || 0),
        allow_export: $("#v30-mg-export", root).checked,
        export_limit_kw: $("#v30-mg-export", root).checked ? 2000.0 : 0.0,
        enable_dynamic_capacity: $("#v30-mg-xfmr", root).checked,
        deferrable_loads: evKwh > 0 ? [{ name: "EV超充", start_hour: sh, end_hour: eh, max_power_kw: 400, energy_kwh: evKwh, flexible: true }] : [],
      });
      badge.style.display = "inline-flex";
      badge.className = "status-tag " + (r.backfeed_violation_steps === 0 ? "st-ok" : "st-danger");
      badge.textContent = r.backfeed_violation_steps === 0 ? `防逆流合规 · ${r.solve_ms}ms` : `反送越界 ${r.backfeed_violation_steps} 步`;
      out.innerHTML = `<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;">`
        + `<div><span style="color:var(--text-3);">光伏消纳 / 弃光</span><br><b class="num">${Number(r.pv_used_kwh).toFixed(0)} / ${Number(r.pv_curtailed_kwh).toFixed(0)} kWh</b></div>`
        + `<div><span style="color:var(--text-3);">自发自用率</span><br><b class="num">${(Number(r.self_consumption_rate) * 100).toFixed(1)}%</b></div>`
        + `<div><span style="color:var(--text-3);">电网最大取电</span><br><b class="num">${Number(r.grid_peak_kw).toFixed(0)} kW</b></div>`
        + `<div><span style="color:var(--text-3);">未满足 EV 电量</span><br><b class="num">${Number(r.deferrable_unserved_kwh).toFixed(1)} kWh</b></div>`
        + `<div><span style="color:var(--text-3);">净电费 / 现金节省（不含折旧）</span><br><b class="num">¥${Number(r.microgrid_bill_yuan).toLocaleString("zh-CN", { maximumFractionDigits: 0 })} / ¥${Number(r.cash_bill?.cash_saving_yuan ?? r.bill_saving_yuan).toLocaleString("zh-CN", { maximumFractionDigits: 0 })}</b></div>`
        + `<div><span style="color:var(--text-3);">电池最高温</span><br><b class="num">${Number(r.max_battery_temp_c).toFixed(1)} ℃</b></div>`
        + `</div>`;
      chartEl.style.display = "block";
      const p = chartPalette();
      const hrs = (r.grid_import_kw || []).map((_, i) => `${String(Math.floor(i / 4)).padStart(2, "0")}:${String((i % 4) * 15).padStart(2, "0")}`);
      const series = [
        { name: "基准负荷", type: "line", data: r.load_kw, symbol: "none", itemStyle: { color: p.text }, lineStyle: { color: p.text, width: 1.3, type: "dashed" } },
        { name: "电网取电", type: "line", data: r.grid_import_kw, symbol: "none", itemStyle: { color: p.discharge }, lineStyle: { color: p.discharge, width: 2 } },
        { name: "光伏出力", type: "line", data: r.pv_kw, symbol: "none", itemStyle: { color: "#d97706" }, lineStyle: { color: "#d97706", width: 1.6 }, areaStyle: { color: "#f59e0b", opacity: 0.14 } },
        { name: "EV/可平移", type: "bar", data: r.deferrable_kw, itemStyle: { color: p.charge, opacity: 0.45 } },
      ];
      if (r.transformer_limit_kw) {
        series.push({ name: "变压器上限", type: "line", data: hrs.map(() => r.transformer_limit_kw), symbol: "none", itemStyle: { color: "#dc2626" }, lineStyle: { color: "#dc2626", width: 1.4, type: "dotted" } });
      }
      mountChart(chartEl, {
        ...chartOption(),
        grid: { left: 12, right: 16, top: 32, bottom: 12, containLabel: true },
        legend: { top: 0, textStyle: { color: p.text, fontSize: 10 } },
        xAxis: axis({ type: "category", data: hrs, axisLabel: { ...AX_TEXT(), interval: 11 } }),
        yAxis: axis({ type: "value", name: "kW", nameTextStyle: { color: p.title, fontSize: 9.5 } }),
        series,
      });
      toast("光储充联合优化完成", "ok");
    } catch (e) {
      out.textContent = "联合优化失败：" + (e.message || "未知错误");
    } finally {
      mgBtn.disabled = false;
    }
  });
  const stBtn = $("#v32-stack-run", root);
  if (stBtn) stBtn.addEventListener("click", async () => {
    const out = $("#v32-mkt-out", root);
    const badge = $("#v32-mkt-badge", root);
    const chartEl = $("#v32-stack-chart", root);
    stBtn.disabled = true;
    out.textContent = "正在执行套利 + 调频 + 备用收益叠加…";
    try {
      const r = await API.post("/api/market/stack", {
        reg_base: Number($("#v32-reg", root).value) || 0,
        up_base: Number($("#v32-up", root).value) || 0,
        down_base: Number($("#v32-dn", root).value) || 0,
        enable_carbon: $("#v32-c-on", root).checked,
      });
      const fmtM = (v) => (v < 0 ? "-¥" : "¥") + Math.abs(Number(v || 0)).toLocaleString("zh-CN", { maximumFractionDigits: 0 });
      badge.style.display = "inline-flex";
      badge.className = "status-tag st-ok";
      badge.textContent = `较纯套利 ${r.uplift_yuan >= 0 ? "+" : ""}${fmtM(r.uplift_yuan)} · ${r.solve_ms}ms`;
      out.innerHTML = `<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;">`
        + `<div><span style="color:var(--text-3);">叠加净收益</span><br><b class="num" style="color:var(--accent);">${fmtM(r.stacked_net_yuan)}</b></div>`
        + `<div><span style="color:var(--text-3);">套利 / 纯套利基线</span><br><b class="num">${fmtM(r.arbitrage_yuan)} / ${fmtM(r.base_net_yuan)}</b></div>`
        + `<div><span style="color:var(--text-3);">调频 / 上 / 下备用</span><br><b class="num">${fmtM(r.reg_rev_yuan)} / ${fmtM(r.up_rev_yuan)} / ${fmtM(r.down_rev_yuan)}</b></div>`
        + `<div><span style="color:var(--text-3);">衰减(常规/调频预留)</span><br><b class="num">${fmtM(r.degradation_yuan)} / ${fmtM(r.reg_deg_yuan)}</b></div>`
        + `<div><span style="color:var(--text-3);">日碳排(前 → 后)</span><br><b class="num">${Number(r.base_carbon_kg).toLocaleString("zh-CN", { maximumFractionDigits: 0 })} → ${Number(r.carbon_emission_kg).toLocaleString("zh-CN", { maximumFractionDigits: 0 })} kg</b></div>`
        + `</div>`;
      chartEl.style.display = "block";
      const p = chartPalette();
      const hrs = (r.net_power_kw || []).map((_, i) => `${String(Math.floor(i / 4)).padStart(2, "0")}:${String((i % 4) * 15).padStart(2, "0")}`);
      mountChart(chartEl, {
        ...chartOption(),
        grid: { left: 12, right: 16, top: 44, bottom: 12, containLabel: true },
        legend: { top: 0, textStyle: { color: p.text, fontSize: 10 } },
        xAxis: axis({ type: "category", data: hrs, axisLabel: { ...AX_TEXT(), interval: 11 } }),
        yAxis: axis({ type: "value", name: "kW", nameGap: 10, nameTextStyle: { color: p.title, fontSize: 9.5 } }),
        series: [
          { name: "电池净功率", type: "line", data: r.net_power_kw, symbol: "none", itemStyle: { color: p.discharge }, lineStyle: { color: p.discharge, width: 1.8 } },
          { name: "二次调频", type: "bar", stack: "res", data: r.reserve_reg_kw, itemStyle: { color: "#0f766e", opacity: 0.65 } },
          { name: "上旋转备用", type: "bar", stack: "res", data: r.reserve_up_kw, itemStyle: { color: "#d97706", opacity: 0.55 } },
          { name: "下旋转备用", type: "bar", stack: "res", data: r.reserve_down_kw, itemStyle: { color: p.charge, opacity: 0.45 } },
        ],
      });
      toast("收益叠加优化完成", "ok");
    } catch (e) {
      out.textContent = "收益叠加失败：" + (e.message || "未知错误");
    } finally {
      stBtn.disabled = false;
    }
  });
  const prBtn = $("#v32-pareto-run", root);
  if (prBtn) prBtn.addEventListener("click", async () => {
    const chartEl = $("#v32-pareto-chart", root);
    prBtn.disabled = true;
    try {
      const r = await API.post("/api/carbon/pareto", {});
      const pts = r.points || [];
      chartEl.style.display = "block";
      const p = chartPalette();
      mountChart(chartEl, {
        ...chartOption(),
        grid: { left: 12, right: 16, top: 30, bottom: 26, containLabel: true },
        legend: { top: 0, textStyle: { color: p.text, fontSize: 10 } },
        xAxis: axis({ type: "value", name: "碳排(kg)", nameLocation: "middle", nameGap: 24, scale: true, nameTextStyle: { color: p.title, fontSize: 9.5 } }),
        yAxis: axis({ type: "value", name: "经济成本(元)", scale: true, nameTextStyle: { color: p.title, fontSize: 9.5 } }),
        series: [{
          name: "成本-碳排 Pareto 前沿",
          type: "line",
          data: pts.map((pt) => [pt.carbon_emission_kg, pt.econ_cost_yuan]),
          symbol: "circle",
          symbolSize: 7,
          itemStyle: { color: "#0f766e" },
          lineStyle: { color: "#0f766e", width: 2 },
        }],
      });
      toast("碳排 Pareto 前沿计算完成", "ok");
    } catch (e) {
      toast("Pareto 计算失败：" + (e.message || "未知错误"), "err");
    } finally {
      prBtn.disabled = false;
    }
  });
}

/* ============================================================
   页面3 · 负荷预测
   ============================================================ */
function renderForecast(root, d) {
  const k = d.kpis;
  const physStr = (k.phys_imp >= 0 ? "+" : "") + k.phys_imp.toFixed(1) + "%";
  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1 class="large-title">负荷预测</h1>
      </div>
      <div class="page-header-actions">
        <button class="btn" id="btn-refc" type="button">${ico("refresh")} 重新预测</button>
        <button class="btn" id="btn-mccfg" type="button" aria-expanded="false" aria-controls="fc-mccfg">${ico("gear")} 模型配置</button>
      </div>
    </div>
    <div class="ai-expander open" id="fc-mccfg" style="display:none;margin-bottom:16px;">
      <div class="body" style="display:block;padding-top:16px;">
        <div class="grid grid-2" style="gap:12px 18px;">
          <div class="field"><label for="xgb-depth">最大树深度 (3-12)</label><input type="number" id="xgb-depth" aria-label="最大树深度" min="3" max="12" step="1" required value="${State.boot.params.xgb_max_depth}"></div>
          <div class="field"><label for="xgb-tc">启用温度物理修正</label><label class="switch"><input type="checkbox" id="xgb-tc" aria-label="启用温度物理修正" ${State.boot.params.xgb_temp_corr ? "checked" : ""}><span class="track"></span></label></div>
          <div class="field"><label for="xgb-lr">学习率 (0.01-0.5)</label><input type="number" id="xgb-lr" aria-label="学习率" min="0.01" max="0.5" step="0.01" required value="${State.boot.params.xgb_lr}"></div>
          <div class="field"><label for="xgb-floor">启用工艺负荷保底</label><label class="switch"><input type="checkbox" id="xgb-floor" aria-label="启用工艺负荷保底" ${State.boot.params.xgb_floor ? "checked" : ""}><span class="track"></span></label></div>
          <div class="field"><label for="xgb-n">估计器数量 (50-500)</label><input type="number" id="xgb-n" aria-label="估计器数量" min="50" max="500" step="10" required value="${State.boot.params.xgb_n_est}"></div>
          <div class="field"><label for="xgb-rec">启用递归预测</label><label class="switch"><input type="checkbox" id="xgb-rec" aria-label="启用递归预测" ${State.boot.params.xgb_recursive ? "checked" : ""}><span class="track"></span></label></div>
        </div>
      </div>
    </div>

    <div class="kpi-grid">
      <div class="kpi-card"><div class="kpi-label"><span class="term-tip" title="MAPE（平均绝对百分比误差）：预测值与真实值偏差的平均百分比，越低越准。10%以内对调度决策已经足够可靠。">预测 MAPE</span></div>
        <div class="kpi-value tone-blue num">${k.mape.toFixed(1)}<span class="kpi-unit">%</span></div></div>
      <div class="kpi-card"><div class="kpi-label">峰值负荷</div>
        <div class="kpi-value tone-blue num">${fmtNum(k.peak)}<span class="kpi-unit">kW</span></div>
        ${k.is_custom ? `<div class="kpi-sub" style="color:var(--energy-discharge);">${ico("warn")} 基于上传数据</div>` : ""}</div>
      <div class="kpi-card"><div class="kpi-label">谷值负荷</div>
        <div class="kpi-value tone-blue num">${fmtNum(k.valley)}<span class="kpi-unit">kW</span></div></div>
      <div class="kpi-card"><div class="kpi-label"><span class="term-tip" title="引入传热学温度修正后，预测误差相对纯AI拟合下降的百分比。">物理修正增益</span></div>
        <div class="kpi-value tone-warn num">${physStr}</div></div>
    </div>

    <div class="section-title">次日96点负荷预测曲线</div>
    <div class="grid grid-3-2">
      <div class="chart-card"><div class="chart" id="fc-main" style="height:380px;"></div></div>
      <div>
        <div class="chart-card"><div class="chart-title">XGBoost特征重要性（模型真实输出）</div><div class="chart" id="fc-fi" style="height:210px;"></div></div>
        ${d.feature_importance.length === 0 ? `
        <div class="empty-state" style="margin-top:12px;">
          <div class="ico">${ico("cpu")}</div><div class="t">模型尚未训练</div>
          <div class="d">开启 XGBoost 负荷预测并运行一次调度后，<br>这里会展示模型学到的关键特征（滞后负荷、时段、温度等）</div>
          <button class="btn btn-primary btn-sm" style="margin-top:10px;" id="btn-enable-ml">${ico("play")} 去开启预测并运行</button>
        </div>` : ""}
        <div class="panel-card" style="margin-top:12px;">
          <div class="panel-title">${ico("thermometer")} 传热学物理修正</div>
          <div class="metric-row"><span class="metric-label">商业冷负荷</span><span class="metric-value" style="color:var(--blue);">+4-6%/℃</span></div>
          <div class="metric-row"><span class="metric-label">工业制冷负荷</span><span class="metric-value" style="color:var(--accent);">+2-3%/℃</span></div>
          <div class="metric-row"><span class="metric-label">工艺保底</span><span class="metric-value" style="color:var(--accent);">最低负荷约束</span></div>
        </div>
      </div>
    </div>

    <div class="section-title">模型解释面板 · 预测是怎么做出来的</div>
    <div class="grid grid-2-1-2">
      <div class="chart-card"><div class="chart-title">误差分布（MAPE）</div><div class="chart" id="fc-hist" style="height:210px;"></div></div>
      <div class="panel-card" style="display:flex;flex-direction:column;justify-content:center;text-align:center;">
        <div class="panel-title" style="text-align:center;">${ico("thermometer")} 物理修正效果</div>
        <div style="font-size:26px;color:var(--accent);font-weight:700;font-family:var(--font-num);">${physStr}</div>
        <div style="font-size:10px;color:var(--text-3);">准确率提升</div>
        <div class="metric-row" style="margin-top:10px;border:none;"><span class="metric-label">纯AI拟合</span><span class="metric-value" style="color:var(--danger);">MAPE ${k.mape_raw.toFixed(1)}%</span></div>
        <div class="metric-row" style="border:none;"><span class="metric-label">+物理修正</span><span class="metric-value" style="color:var(--accent);">MAPE ${k.mape.toFixed(1)}%</span></div>
      </div>
      <div class="chart-card"><div class="chart-title">日期类型负荷形态</div><div class="chart" id="fc-profile" style="height:210px;"></div></div>
    </div>
  `;
  let refcInFlight = false;
  $("#btn-refc", root).addEventListener("click", async (e) => {
    if (refcInFlight) return;
    const btn = e.currentTarget;
    const depthEl = $("#xgb-depth", root);
    const lrEl = $("#xgb-lr", root);
    const nEl = $("#xgb-n", root);
    const depthVal = Number(depthEl.value);
    const lrVal = Number(lrEl.value);
    const nVal = Number(nEl.value);
    if (!depthEl.checkValidity() || !Number.isInteger(depthVal) || depthVal < 3 || depthVal > 12) {
      if ($("#fc-mccfg", root).style.display === "none") $("#btn-mccfg", root).click();
      depthEl.reportValidity();
      toast("预测参数更新失败：最大树深度须为 3 ~ 12 之间的整数", "err");
      return;
    }
    if (!lrEl.checkValidity() || !Number.isFinite(lrVal) || lrVal < 0.01 || lrVal > 0.5) {
      if ($("#fc-mccfg", root).style.display === "none") $("#btn-mccfg", root).click();
      lrEl.reportValidity();
      toast("预测参数更新失败：学习率须在 0.01 ~ 0.5 之间", "err");
      return;
    }
    if (!nEl.checkValidity() || !Number.isFinite(nVal) || nVal < 50 || nVal > 500) {
      if ($("#fc-mccfg", root).style.display === "none") $("#btn-mccfg", root).click();
      nEl.reportValidity();
      toast("预测参数更新失败：估计器数量须在 50 ~ 500 之间", "err");
      return;
    }
    refcInFlight = true;
    const origHtml = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = "预测中…";
    try {
      const p = State.boot.params;
      await API.post("/api/params", {
        xgb_max_depth: depthVal,
        xgb_lr: lrVal,
        xgb_n_est: nVal,
        xgb_temp_corr: $("#xgb-tc", root).checked,
        xgb_floor: $("#xgb-floor", root).checked,
        xgb_recursive: $("#xgb-rec", root).checked,
        clear_cache: true,
      });
      p.xgb_max_depth = depthVal;
      p.xgb_lr = lrVal;
      p.xgb_n_est = nVal;
      p.xgb_temp_corr = $("#xgb-tc", root).checked;
      p.xgb_floor = $("#xgb-floor", root).checked;
      p.xgb_recursive = $("#xgb-rec", root).checked;
      toast("已重新预测", "ok");
      App.runSolve();
    } catch (err) {
      toast("预测参数更新失败：" + (err.message || "服务暂不可用"), "err");
    } finally {
      refcInFlight = false;
      btn.disabled = false;
      btn.innerHTML = origHtml;
    }
  });
  $("#btn-mccfg", root).addEventListener("click", (e) => {
    const btn = e.currentTarget;
    const box = $("#fc-mccfg", root);
    const willShow = box.style.display === "none";
    box.style.display = willShow ? "block" : "none";
    box.classList.toggle("open", willShow);
    btn.setAttribute("aria-expanded", String(willShow));
  });
  const enBtn = $("#btn-enable-ml", root);
  if (enBtn) enBtn.addEventListener("click", async () => {
    await API.post("/api/params", { use_ml_forecast: true, clear_cache: true });
    toast("已开启 XGBoost 预测，正在重新计算…");
    App.runSolve();
  });
  chartLoad($("#fc-main", root), d, false);
  if (d.feature_importance.length) {
    chartHBar($("#fc-fi", root), d.feature_importance.map((x) => x.name),
      d.feature_importance.map((x) => x.value / 100), { fmt: (v) => (v * 100).toFixed(1) + "%", max: Math.max(...d.feature_importance.map((x) => x.value / 100)) * 1.3 });
  } else {
    chartHBar($("#fc-fi", root), ["（模型未训练）"], [0.0], { fmt: () => "-" });
  }
  // 无实际负荷时后端返回 synthetic=true（空直方图）——明确显示"暂无数据"而非编造分布
  const histEl = $("#fc-hist", root);
  if (d.error_hist_synthetic) {
    const box = histEl.closest ? histEl.closest(".panel-card") : null;
    if (box && box.querySelector(".panel-title")) {
      box.querySelector(".panel-title").insertAdjacentHTML("beforeend",
        ` <span class="status-tag st-warn">暂无实际数据</span>`);
    }
  } else {
    chartHist(histEl, d.error_hist);
  }
  chartProfile($("#fc-profile", root), d.weekday_profile);
}

/* ============================================================
   页面4 · 电池热管理
   ============================================================ */
function socRing(pct) {
  const r = 26, c = 2 * Math.PI * r;
  const off = c * (1 - pct / 100);
  return `<svg width="64" height="64" style="flex-shrink:0;">
    <circle cx="32" cy="32" r="${r}" stroke="var(--bg-grouped)" stroke-width="5" fill="none"/>
    <circle cx="32" cy="32" r="${r}" stroke="var(--accent)" stroke-width="5" fill="none"
      stroke-dasharray="${c.toFixed(1)}" stroke-dashoffset="${off.toFixed(1)}" stroke-linecap="round" transform="rotate(-90 32 32)"/>
    <text x="32" y="37" text-anchor="middle" fill="var(--label-1)" font-size="14" font-weight="600" style="font-variant-numeric:tabular-nums;">${pct.toFixed(0)}%</text></svg>`;
}

function renderThermal(root, d) {
  const eng = State.thermalMode === "eng";
  const r = (eng ? d.eng : d.pure_econ).report;
  const cur = d.current;
  const modeTag = eng
    ? `<span class="status-pill safe"><span class="status-dot"></span>工程可行策略</span>`
    : `<span class="status-pill danger"><span class="status-dot"></span>纯经济策略（无热约束）</span>`;
  const tempVal = Number(r.max_battery_temp_c || 0);
  const tInfo = tempBadgeInfo(tempVal);
  const tempMargin = (45 - tempVal).toFixed(1);
  const tempPct = Math.min(100, Math.max(16, ((tempVal - 20) / 28) * 100));
  const scopes = { "全天 00-24": [0, 24], "凌晨 00-08": [0, 8], "日间 08-16": [8, 16], "晚峰 16-24": [16, 24] };

  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1 class="large-title">电池热管理</h1>
      </div>
      <div class="page-header-actions">
        <span class="status-pill safe"><span class="status-dot"></span>同步联动已启用</span>
      </div>
    </div>

    <div class="demo-banner" style="margin-bottom:20px;">
      <div class="demo-banner-left" style="gap:12px;">
        <label class="switch"><input type="checkbox" id="th-toggle" aria-label="将热安全约束与寿命衰减成本计入 MILP 目标函数" ${eng ? "checked" : ""}><span class="track"></span></label>
        <label for="th-toggle">将热安全约束与寿命衰减成本计入 MILP 目标函数</label>
      </div>
      <div>${modeTag}</div>
    </div>

    <div class="kpi-grid">
      <div class="kpi-card">
        <div class="kpi-label"><span>日净收益</span><span class="num" style="font-size:11px;color:var(--label-3)">NET PROFIT</span></div>
        <div class="kpi-value num" style="color:var(--accent-text);">${fmtMoney(r.net_revenue_yuan)}</div>
        <div class="kpi-delta num"><span>套利 ${fmtMoney(r.arbitrage_revenue_yuan)} + DR ${fmtMoney(r.dr_subsidy_yuan)}</span><span class="delta-neg">-${fmtMoney(r.degradation_cost_yuan)}</span></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label"><span>日衰减成本</span><span class="num" style="font-size:11px;color:var(--label-3)">EFC</span></div>
        <div class="kpi-value num" style="color:var(--energy-thermal);">${fmtMoney(r.degradation_cost_yuan)}</div>
        <div class="kpi-delta num"><span>等效循环</span><span>${r.equivalent_cycles.toFixed(3)} 次</span></div>
      </div>
      <div class="kpi-card" style="flex-direction:row;align-items:center;gap:14px;">
        ${socRing(cur.soc)}
        <div style="min-width:0;">
          <div class="kpi-label">当前 SOC</div>
          <div style="font-size:14px;font-weight:600;margin-top:4px;color:var(--label-1);">${esc(cur.label)}</div>
          <div class="kpi-sub num">窗口 ${d.soc_range[0]}% – ${d.soc_range[1]}%</div>
        </div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label"><span>最高电芯温度</span><span class="status-pill ${tInfo.pill}">${tInfo.label}</span></div>
        <div class="kpi-value num">${tempVal.toFixed(1)}<span class="kpi-unit">°C</span></div>
        <div class="kpi-bar-mini"><div class="kpi-bar-fill" style="width:${tempPct.toFixed(1)}%;background:${tInfo.bar}"></div></div>
        <div class="kpi-delta num"><span>${esc(cur.label)} ${cur.temp.toFixed(1)}°C</span><span class="${tInfo.cls}">${tempVal >= 45 ? `超限 ${Math.abs(Number(tempMargin))}°C` : `余量 ${tempMargin}°C`}</span></div>
      </div>
    </div>

    <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin:22px 0 14px;flex-wrap:wrap;">
      <div class="subtabs" style="margin-bottom:0;">
        <button class="subtab active" data-t="coupled" type="button">联动诊断</button>
        <button class="subtab" data-t="load" type="button">负荷对比</button>
        <button class="subtab" data-t="rev" type="button">收益分解</button>
      </div>
      <div style="display:flex;align-items:center;gap:8px;">
        <label style="font-size:12px;color:var(--label-2);">时间窗口</label>
        <select id="th-scope" aria-label="功率曲线对比口径" style="background:var(--bg-grouped);color:var(--label-1);border:none;border-radius:999px;padding:6.5px 14px;font-size:12.5px;font-weight:500;">
          ${Object.keys(scopes).map((s) => `<option>${s}</option>`).join("")}
        </select>
      </div>
    </div>

    <div class="tabpane active" data-t="coupled">
      <div class="stack">
        <div class="card">
          <div class="card-head">
            <div>
              <div class="card-title">电芯温度 vs 环境温度（安全红线 45°C）</div>
            </div>
            <div class="legend-row">
              <span class="legend-item"><span class="legend-dot" style="background:var(--thermal)"></span>电芯温度</span>
              <span class="legend-item"><span class="legend-dot" style="background:var(--accent)"></span>环境温度</span>
            </div>
          </div>
          <div class="chart" id="th-temp" style="height:242px;"></div>
        </div>
        <div class="card">
          <div class="card-head">
            <div>
              <div class="card-title">同步功率与 SOC 曲线</div>
            </div>
            <div class="legend-row">
              <span class="legend-item"><span class="legend-dot" style="background:var(--discharge)"></span>放电</span>
              <span class="legend-item"><span class="legend-dot" style="background:var(--charge)"></span>充电</span>
              <span class="legend-item"><span class="legend-dot" style="background:var(--accent)"></span>SOC (%)</span>
            </div>
          </div>
          <div class="chart" id="th-power" style="height:232px;"></div>
        </div>
      </div>
    </div>
    <div class="tabpane" data-t="load"><div class="card"><div class="chart" id="th-load" style="height:360px;"></div></div></div>
    <div class="tabpane" data-t="rev"><div class="card"><div class="chart" id="th-rev" style="height:360px;"></div></div></div>
    <div class="price-legend">${(() => {
      const pps = engineCfg().price_periods || [];
      if (!pps.length) return `<span class="lg" style="opacity:.6;">电价时段未配置（设置页可配置）</span>`;
      return pps.map((pp) => {
        const clsColor = { valley: "rgba(255,138,61,0.35)", flat: "rgba(133,129,143,0.25)", peak: "rgba(255,176,32,0.35)", sharp: "rgba(255,92,92,0.4)" };
        return `<span class="lg"><i style="background:${clsColor[pp.cls] || "rgba(133,129,143,0.25)"};"></i>${esc(pp.name)} ${(pp.price ?? 0).toFixed ? pp.price.toFixed(2) : pp.price}元/kWh</span>`;
      }).join("");
    })()}</div>

    <div class="section-title">${ico("clipboard")} 需求响应事件日志（24小时调度记录）</div>
    <div class="table-wrap"><table class="dtable">
      <thead><tr><th scope="col">时间</th><th scope="col">事件类型</th><th scope="col">动作</th><th scope="col">校验 / 驳回原因</th><th style="text-align:center;">结果</th><th class="r">净收益</th></tr></thead>
      <tbody>${d.dr_log.map((row) => {
        const rej = row.status === "拒绝";
        const reasonTip = row.reason ? ` title="${esc(row.reason)}"` : "";
        return `<tr style="${rej ? "background:var(--danger-soft);" : ""}">
          <td class="num">${esc(row.time)}</td><td>${esc(row.type)}</td><td>${esc(row.action)}</td>
          <td${reasonTip}>${iconize(row.thermal)}</td>
          <td style="text-align:center;"><span class="status-tag ${rej ? "st-danger" : "st-ok"}">${esc(row.status)}</span></td>
          <td class="r" style="color:${rej ? "var(--text-3)" : "var(--accent)"};font-weight:600;">${esc(row.net)}</td></tr>`;
      }).join("")}</tbody></table></div>

    <div class="section-title">${ico("gauge")} 热模型与寿命衰减参数</div>
    <div class="grid grid-2">
      <div class="panel-card">
        <div class="panel-title">一阶RC热模型</div>
        <div style="font-family:JetBrains Mono,monospace;font-size:10px;color:var(--text-3);margin-bottom:10px;">
          C·dT/dt = I²R + Q_reaction - (T-T_amb)/R_th</div>
        <div class="metric-row"><span class="metric-label">热容 C</span><span class="metric-value">${thermalVal("capacity_kj_k", " kJ/K")}</span></div>
        <div class="metric-row"><span class="metric-label">热阻 R_th</span><span class="metric-value">${thermalVal("resistance_k_w", " K/W")}</span></div>
        <div class="metric-row"><span class="metric-label">内阻 R</span><span class="metric-value">${thermalVal("internal_resistance_mohm", " mΩ")}</span></div>
        <div class="metric-row"><span class="metric-label">环境温度</span><span class="metric-value">${d.ambient_mean.toFixed(1)}℃</span></div>
        <div class="metric-row"><span class="metric-label">降额阈值</span><span class="metric-value" style="color:var(--accent);">${thermalVal("temp_normal_max", "℃")}</span></div>
        <div class="metric-row"><span class="metric-label">停止阈值</span><span class="metric-value" style="color:var(--danger);">${thermalVal("temp_safe_max", "℃")}</span></div>
      </div>
      <div class="chart-card"><div class="chart" id="th-decay" style="height:230px;"></div></div>
    </div>

    <div class="section-title" style="margin-top:20px;">${ico("thermometer")} 2-RC 液冷/HVAC 与扩展老化对比</div>
    <div class="panel-card" id="v30-phys-card">
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:12.5px;">
        <label>HVAC COP <input id="v30-cop" type="number" min="0.5" max="8" step="0.5" value="3.0" class="input" style="width:70px;margin-left:4px;"></label>
        <label>设定温度(℃) <input id="v30-setp" type="number" min="15" max="42" step="1" value="28" class="input" style="width:70px;margin-left:4px;"></label>
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" id="v30-ta" checked> 温度老化</label>
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" id="v30-ca" checked> 日历老化</label>
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" id="v30-sd"> 自放电</label>
        <button class="btn btn-sm" id="v30-phys-run">${ico("play")} 运行 2-RC 与老化对比</button>
      </div>
      <div id="v30-phys-out" style="margin-top:10px;font-size:12.5px;color:var(--text-2);"></div>
      <div id="v30-phys-chart" style="width:100%;height:230px;margin-top:10px;display:none;"></div>
    </div>
  `;
  // 交互
  $("#th-toggle", root).addEventListener("change", (e) => {
    State.thermalMode = e.target.checked ? "eng" : "econ";
    App.renderPage("thermal", true);
  });
  $("#th-scope", root).addEventListener("change", (e) => {
    State.thermalScope = scopes[e.target.value];
    // 重绘温度/负荷/功率三个图的范围
    State.charts.forEach(unmountChart); State.charts = [];
    mountThermalCharts(root, d);
  });
  // 页内 tabs（复用 bindSubTabs，删除重复实现）
  bindSubTabs(root);
  mountThermalCharts(root, d);
  const physBtn = $("#v30-phys-run", root);
  if (physBtn) physBtn.addEventListener("click", async () => {
    const out = $("#v30-phys-out", root);
    const chartEl = $("#v30-phys-chart", root);
    physBtn.disabled = true;
    out.textContent = "正在计算 2-RC 热响应与扩展老化…";
    try {
      const r = await API.post("/api/physics/compare", {
        hvac_cop: Number($("#v30-cop", root).value) || 3.0,
        hvac_setpoint_c: Number($("#v30-setp", root).value) || 28.0,
        enable_temp_aging: $("#v30-ta", root).checked,
        enable_calendar_aging: $("#v30-ca", root).checked,
        enable_self_discharge: $("#v30-sd", root).checked,
      });
      out.innerHTML = `<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;">`
        + `<div><span style="color:var(--text-3);">1-RC / 2-RC 最高温</span><br><b class="num">${r.rc1.max_temp_c.toFixed(1)} / ${r.rc2.max_core_temp_c.toFixed(1)} ℃</b></div>`
        + `<div><span style="color:var(--text-3);">HVAC 耗电 / 成本</span><br><b class="num">${r.rc2.hvac_energy_kwh.toFixed(1)} kWh / ¥${r.rc2.hvac_cost_yuan.toFixed(1)}</b></div>`
        + `<div><span style="color:var(--text-3);">基础 / 扩展衰减</span><br><b class="num">¥${r.degradation.base_yuan.toFixed(1)} / ¥${r.degradation.total_ext_yuan.toFixed(1)}</b></div>`
        + `<div><span style="color:var(--text-3);">其中日历老化</span><br><b class="num">¥${r.degradation.calendar_ext_yuan.toFixed(1)}</b></div>`
        + `<div><span style="color:var(--text-3);">基础 / 扩展净收益</span><br><b class="num">¥${r.degradation.base_net_yuan.toFixed(1)} / ¥${r.degradation.ext_net_yuan.toFixed(1)}</b></div>`
        + `</div>`;
      chartEl.style.display = "block";
      const p = chartPalette();
      const hrs = (r.rc1.temp_c || []).map((_, i) => `${String(Math.floor(i / 4)).padStart(2, "0")}:${String((i % 4) * 15).padStart(2, "0")}`);
      mountChart(chartEl, {
        ...chartOption(),
        grid: { left: 12, right: 16, top: 30, bottom: 12, containLabel: true },
        legend: { top: 0, textStyle: { color: p.text, fontSize: 10 } },
        xAxis: axis({ type: "category", data: hrs, axisLabel: { ...AX_TEXT(), interval: 11 } }),
        yAxis: [
          axis({ type: "value", name: "℃", nameTextStyle: { color: p.title, fontSize: 9.5 } }),
          axis({ type: "value", name: "kW", nameTextStyle: { color: p.title, fontSize: 9.5 }, splitLine: { show: false } }),
        ],
        series: [
          { name: "1-RC 温度", type: "line", data: r.rc1.temp_c, symbol: "none", itemStyle: { color: p.text }, lineStyle: { color: p.text, width: 1.3, type: "dashed" } },
          { name: "2-RC 核心温", type: "line", data: r.rc2.core_temp_c, symbol: "none", itemStyle: { color: "#dc2626" }, lineStyle: { color: "#dc2626", width: 1.8 } },
          { name: "2-RC 壳体温", type: "line", data: r.rc2.surf_temp_c, symbol: "none", itemStyle: { color: "#d97706" }, lineStyle: { color: "#d97706", width: 1.4 } },
          { name: "HVAC 功率", type: "bar", yAxisIndex: 1, data: r.rc2.hvac_power_kw, itemStyle: { color: p.charge, opacity: 0.35 } },
        ],
      });
      toast("2-RC 与扩展老化对比完成", "ok");
    } catch (e) {
      out.textContent = "对比失败：" + (e.message || "未知错误");
    } finally {
      physBtn.disabled = false;
    }
  });
}

function mountThermalCharts(root, d) {
  const eng = State.thermalMode === "eng";
  const r = (eng ? d.eng : d.pure_econ).report;
  chartTemp($("#th-temp", root), d, State.thermalScope);
  chartLoad($("#th-load", root), d, true, eng ? "eng" : "pure_econ");
  chartPowerDual($("#th-power", root), d, State.thermalScope);
  // 联动诊断双图同步十字准星（Apple HIG charts.md：关联因果同屏可比）
  const tEl = $("#th-temp", root);
  const pEl = $("#th-power", root);
  if (typeof echarts !== "undefined" && tEl && pEl && tEl.__chart && pEl.__chart) {
    tEl.__chart.group = "thermal-sync";
    pEl.__chart.group = "thermal-sync";
    echarts.connect("thermal-sync");
  }
  chartWaterfall($("#th-rev", root), {
    x: ["峰谷套利", "DR补贴", "衰减成本", "净收益"],
    y: [r.arbitrage_revenue_yuan, r.dr_subsidy_yuan, -r.degradation_cost_yuan],
    total: r.net_revenue_yuan,
  }, true);
  const decay = socDegradationCoeffs();
  const decayKnown = decay.filter((v) => v !== null);
  // 系数缺失（后端没下发）时图上明说"引擎参数未下发"，而不是拿一份前端抄来的
  // 常数顶上去——那是第二套口径的入口。图题由 ECharts 画，故加在这里。
  chartHBar($("#th-decay", root), SOC_BANDS.map((b) => b.label), decay, {
    title: decayKnown.length ? "SOC区间寿命衰减系数" : "SOC区间寿命衰减系数（引擎参数未下发）",
    showX: true,
    max: Math.max(3.6, ...decayKnown) * 1.2,
    fmt: (v) => (v === null || v === undefined ? "—" : v.toFixed(1) + "x"),
  });
  reflowCharts();
}

/* ============================================================
   页面5 · 需求响应
   ============================================================ */
function renderDemandResponse(root, d) {
  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1 class="large-title">需求响应管理</h1>
      </div>
    </div>

    <div class="chart-card" style="padding-bottom:12px;">
      <div class="subtabs" style="margin-bottom:0;">
        <button class="subtab active" data-t="manual">${ico("bolt")} 手动触发</button>
        <button class="subtab" data-t="hist">${ico("clipboard")} 历史记录</button>
      </div>
      <div style="padding-top:14px;">
        <div class="tabpane active" data-t="manual">
          <div class="grid grid-3">
            <div style="display:flex;flex-direction:column;gap:10px;">
              <div class="field"><label for="dr-start">开始时间</label><input type="time" id="dr-start" aria-label="开始时间" required value="15:00"></div>
              <div class="field"><label for="dr-end">结束时间</label><input type="time" id="dr-end" aria-label="结束时间" required value="17:00"></div>
            </div>
            <div style="display:flex;flex-direction:column;gap:10px;">
              <div class="field"><label for="dr-target">目标削减功率(kW) (>0 ~ 10000)</label><input type="number" id="dr-target" aria-label="目标削减功率" min="1" max="10000" step="any" required value="400"></div>
              <div class="field"><label for="dr-subsidy">补贴单价(元/kWh) (0 ~ 20)</label><input type="number" id="dr-subsidy" aria-label="补贴单价" min="0" max="20" step="any" required value="0.8"></div>
            </div>
            <div style="display:flex;flex-direction:column;gap:10px;">
              <div class="field"><label for="dr-type">DR类型</label>
                <select id="dr-type" aria-label="DR 类型"><option>削峰</option><option>填谷</option><option>备用</option></select></div>
              <button class="btn btn-primary" id="dr-confirm" style="margin-top:auto;">${ico("check")} 确认触发</button>
            </div>
          </div>
        </div>
        <div class="tabpane" data-t="hist">
          ${d.history.length ? `
          <div class="table-wrap" style="border:none;"><table class="dtable">
            <thead><tr><th scope="col">时间</th><th scope="col">类型</th><th class="r">目标(kW)</th><th class="r">实际响应(kWh)</th><th class="r">补贴(元)</th><th style="text-align:center;">状态</th><th scope="col">拒绝原因</th></tr></thead>
            <tbody>${d.history.map((h) => `
              <tr><td class="num">${esc(h.time)}</td><td>${esc(h.type)}</td><td class="r">${esc(h.target)}</td>
              <td class="r">${esc(h.energy)}</td><td class="r">¥${esc(h.subsidy)}</td>
              <td style="text-align:center;">${h.accepted ? ico("check") + " 接受" : ico("ban") + " 拒绝"}</td>
              <td style="font-size:11.5px;">${esc(h.reason)}</td></tr>`).join("")}</tbody>
          </table></div>` : `
          <div class="empty-state">
            <div class="ico">${ico("inbox")}</div><div class="t">暂无DR事件记录</div>
            <div class="d">切换到「${ico("bolt")} 手动触发」创建一个需求响应事件，或等待电网DR信号接入</div>
          </div>`}
        </div>
      </div>
    </div>

    <div class="kpi-grid" style="margin-top:14px;">
      <div class="kpi-card"><div class="kpi-label">今日 DR 事件</div><div class="kpi-value tone-blue num">${d.kpis.total}</div></div>
      <div class="kpi-card"><div class="kpi-label">累计补贴</div><div class="kpi-value tone-orange num">${fmtMoney(d.kpis.subsidy)}</div></div>
      <div class="kpi-card"><div class="kpi-label">响应电量</div><div class="kpi-value tone-blue num">${fmtNum(d.kpis.energy)}<span class="kpi-unit">kWh</span></div></div>
      <div class="kpi-card"><div class="kpi-label">拒绝次数</div><div class="kpi-value tone-red num">${d.kpis.rejected}</div></div>
    </div>

    <div class="section-title">今日DR事件时间轴</div>
    <div class="grid grid-3-2">
      <div class="chart-card">${d.details.length ? `<div class="chart" id="dr-gantt" style="height:230px;"></div>`
        : `<div class="empty-state" style="border:none;">${ico("inbox")} 当前无需求响应事件</div>`}</div>
      <div class="panel-card">
        <div class="panel-title">${ico("clipboard")} 事件详情</div>
        ${d.details.map((x) => {
          const rate = x.target > 0 ? Math.min(100, x.actual / x.target * 100) : 0;
          return `<div style="padding:8px 0;border-bottom:1px solid var(--border);">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px;">
              <span style="font-weight:600;font-size:12.5px;">DR事件 #${x.idx}</span>
              <span class="status-tag ${x.accepted ? "st-ok" : "st-danger"}">${x.accepted ? ico("check") + " 接受" : ico("cross") + " 拒绝"}</span></div>
            <div class="metric-row" style="border:none;padding:3px 0;"><span class="metric-label">时段</span><span class="metric-value">${esc(x.time)}</span></div>
            <div class="metric-row" style="border:none;padding:3px 0;"><span class="metric-label">目标/实际</span><span class="metric-value">${x.target.toFixed(0)}/${x.actual.toFixed(0)}kW</span></div>
            <div class="metric-row" style="border:none;padding:3px 0;"><span class="metric-label">补贴/净收益</span><span class="metric-value" style="color:var(--accent);">¥${x.subsidy.toFixed(2)}/¥${x.net.toFixed(2)}</span></div>
            <div class="dr-progress"><div style="width:${rate.toFixed(0)}%;"></div></div>
            <div class="dr-progress-label"><span>完成率</span><span>${rate.toFixed(0)}%</span></div>
          </div>`;
        }).join("")}
      </div>
    </div>

    <div class="section-title">三重可行性校验</div>
    <div class="feas-list">
      <div class="feas-item ${d.feasibility.soc_pass ? "pass" : "fail"}">
        <div class="fi">${d.feasibility.soc_pass ? ico("check") : ico("cross")}</div><div class="fn">SOC可行性</div>
        <div class="fr">${esc(d.feasibility.soc_detail || (d.feasibility.soc_pass ? "电量充足 · 可响应" : "可用能量不足"))}</div>
      </div>
      <div class="feas-item ${d.feasibility.power_pass ? "pass" : "fail"}">
        <div class="fi">${d.feasibility.power_pass ? ico("check") : ico("cross")}</div><div class="fn">功率可行性</div>
        <div class="fr">${esc(d.feasibility.power_detail || `≤额定功率${d.feasibility.rated_power}kW`)}</div>
      </div>
      <div class="feas-item ${d.feasibility.temp_pass ? "pass" : "fail"}">
        <div class="fi">${d.feasibility.temp_pass ? ico("check") : ico("cross")}</div><div class="fn">温度可行性</div>
        <div class="fr">${d.feasibility.temp_pass ? `最高${d.feasibility.max_temp.toFixed(1)}℃ · 安全` : `预计${d.feasibility.max_temp.toFixed(1)}℃ · 超温驳回`}</div>
        ${d.feasibility.temp_pass ? "" : `<div class="fs">原因：响应时段温升将超过${d.feasibility.temp_threshold || 45}℃降额阈值。<br>建议：降低该时段放电功率，或改在温度较低时段响应。</div>`}
      </div>
    </div>

    <div class="section-title" style="margin-top:20px;">${ico("plug")} 多站 VPP FlexEnvelope 聚合演练</div>
    <div class="panel-card" id="v33-vpp-card">
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:12.5px;">
        <label>VPP 总调目标(kW) <input id="v33-vpp-target" type="number" step="100" value="1200" class="input" style="width:92px;margin-left:4px;"></label>
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" id="v33-site-b-fault" checked> 站点 B 簇故障</label>
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" id="v33-site-c-vdiff" checked> 站点 C 压差 200mV</label>
        <button class="btn btn-sm" id="v33-vpp-run">${ico("play")} 聚合计算并分配</button>
        <span id="v33-vpp-badge" class="status-tag st-ok" style="display:none;"></span>
      </div>
      <div id="v33-vpp-out" style="margin-top:10px;font-size:12.5px;color:var(--text-2);"></div>
      </div>
      <div id="v33-vpp-chart" style="width:100%;height:220px;margin-top:10px;display:none;"></div>
    </div>
  `;
  // 页内 tabs（复用 bindSubTabs，删除重复实现）
  bindSubTabs(root);
  $("#dr-confirm", root).addEventListener("click", async () => {
    const startEl = $("#dr-start", root), endEl = $("#dr-end", root);
    const targetEl = $("#dr-target", root), subsidyEl = $("#dr-subsidy", root);
    const start = startEl.value, end = endEl.value;
    const targetRaw = targetEl.value.trim(), subsidyRaw = subsidyEl.value.trim();
    const target = Number(targetRaw), subsidy = Number(subsidyRaw);
    const type = $("#dr-type", root).value;
    if (!startEl.checkValidity() || !endEl.checkValidity()) {
      startEl.reportValidity();
      endEl.reportValidity();
      toast("请选择有效的开始与结束时间", "err");
      return;
    }
    if (start >= end) {
      toast("开始时间必须早于结束时间", "err");
      return;
    }
    if (!targetRaw || !Number.isFinite(target) || target <= 0 || target > 10000 || !targetEl.checkValidity()) {
      targetEl.reportValidity();
      toast("目标削减功率须在 (0, 10000] kW 之间（表单范围 1 ~ 10000 kW）", "err");
      return;
    }
    if (!subsidyRaw || !Number.isFinite(subsidy) || subsidy < 0 || subsidy > 20 || !subsidyEl.checkValidity()) {
      subsidyEl.reportValidity();
      toast("补贴单价须在 [0, 20] 元/kWh 之间", "err");
      return;
    }
    try {
      const _fire = (force) => API.post("/api/dr/trigger", { start, end, target, subsidy, dr_type: type, force });
      let r;
      try { r = await _fire(false); }
      catch (e) {
        if (e.status === 409 && e.body && e.body.overlap) {
          const confirmed = await uiConfirm(e.message + "\n\n确要在重叠时段叠加该DR事件？", "操作确认");
          if (!confirmed) return;
          r = await _fire(true); /* 二次确认后强制叠加 */
        } else { toast("触发失败：" + e.message, "err"); return; }
      }
      toast(r.msg);
      App.runSolve();
    } catch (e) { toast("触发失败：" + e.message, "err"); }
  });
  if (d.details.length) chartGantt($("#dr-gantt", root), d.details);
  const vppBtn = $("#v33-vpp-run", root);
  if (vppBtn) vppBtn.addEventListener("click", async () => {
    const out = $("#v33-vpp-out", root);
    const badge = $("#v33-vpp-badge", root);
    const chartEl = $("#v33-vpp-chart", root);
    vppBtn.disabled = true;
    try {
      const target = Number($("#v33-vpp-target", root).value) || 0;
      const bFault = $("#v33-site-b-fault", root).checked ? 1 : 0;
      const cVdiff = $("#v33-site-c-vdiff", root).checked ? 200 : 20;
      const r = await API.post("/api/vpp/dispatch", {
        target_kw: target,
        sites: [
          { site_id: "园区A", rated_power_kw: 1000, rated_capacity_kwh: 2000, soc: 0.65, marginal_deg_cost_yuan_per_kwh: 0.20 },
          { site_id: "园区B", rated_power_kw: 1000, rated_capacity_kwh: 2000, soc: 0.65, rack_fault_bitmap: bFault, marginal_deg_cost_yuan_per_kwh: 0.12 },
          { site_id: "园区C", rated_power_kw: 1000, rated_capacity_kwh: 2000, soc: 0.65, cell_v_diff_mv: cVdiff, marginal_deg_cost_yuan_per_kwh: 0.28 },
        ],
      });
      badge.style.display = "inline-flex";
      const okAll = Math.abs(Number(r.shortfall_kw || 0)) < 1e-3;
      badge.className = "status-tag " + (okAll ? "st-ok" : "st-danger");
      badge.textContent = okAll ? "全额分配完成" : `缺额 ${r.shortfall_kw} kW`;
      const envSites = (r.envelope && r.envelope.sites) || [];
      const fmtK = (v) => Number(v || 0).toLocaleString("zh-CN", { maximumFractionDigits: 1 });
      const rows = envSites.map((s) => (
        `<tr><td>${esc(s.site_id)}</td><td class="r num">${fmtK(s.up_kw)} / ${s.down_kw > 0 ? "-" + fmtK(s.down_kw) : "0"} kW</td>`
        + `<td class="r num"><b>${fmtK(r.allocations[s.site_id])} kW</b></td>`
        + `<td>${s.fault_locked ? '<span class="status-tag st-danger">故障锁定</span>' : s.derated ? '<span class="status-tag st-warn">健康降额</span>' : '<span class="status-tag st-ok">正常</span>'}</td>`
        + `<td style="font-size:11.5px;color:var(--text-3);">${esc((s.reasons || []).join("；") || "—")}</td></tr>`
      )).join("");
      out.innerHTML = `<div style="margin-bottom:6px;font-size:12px;">聚合包络：上调 <b>${fmtK(r.envelope.total_up_kw)} kW</b> / 下调 <b>${r.envelope.total_down_kw > 0 ? "-" + fmtK(r.envelope.total_down_kw) : "0"} kW</b> · 已分配 <b>${fmtK(r.allocated_kw)} kW</b> / 目标 <b>${fmtK(r.target_kw)} kW</b></div>`
        + `<div class="table-wrap"><table class="dtable"><thead><tr><th>站点</th><th class="r">可用包络</th><th class="r">实配指令</th><th>状态</th><th>联锁说明</th></tr></thead><tbody>${rows}</tbody></table></div>`;
      chartEl.style.display = "block";
      const p = chartPalette();
      const names = envSites.map((s) => s.site_id);
      mountChart(chartEl, {
        ...chartOption(),
        grid: { left: 12, right: 16, top: 30, bottom: 12, containLabel: true },
        legend: { top: 0, textStyle: { color: p.text, fontSize: 10 } },
        xAxis: axis({ type: "category", data: names }),
        yAxis: axis({ type: "value", name: "kW", nameTextStyle: { color: p.title, fontSize: 9.5 } }),
        series: [
          { name: "可用上调上限", type: "bar", data: envSites.map((s) => s.up_kw), itemStyle: { color: p.charge, opacity: 0.45 } },
          { name: "实配放电指令", type: "bar", data: names.map((nm) => Math.max(0, Number(r.allocations[nm] || 0))), itemStyle: { color: p.discharge } },
        ],
      });
      toast("VPP 聚合分配完成", "ok");
    } catch (e) {
      out.textContent = "VPP 分配失败：" + (e.message || "未知错误");
    } finally {
      vppBtn.disabled = false;
    }
  });
}

/* ============================================================
   页面6 · 系统设置
   ============================================================ */
/* 设置页渲染器异常兜底——此前 /api/providers 失败时 promise 无人接住，
   页面静默空白 + unhandled rejection。失败时渲染可重试的错误态。 */
async function renderSettings(root) {
  try {
    await _renderSettings(root);
  } catch (e) {
    if (e && e.status === 401) return; // 401 已弹登录层
    console.error("[renderSettings]", e);
    root.innerHTML = `<div class="empty-state" style="margin-top:40px;">
      <div class="ico">${ico("warn")}</div><div class="t">设置页加载失败</div>
      <div class="d">${esc(e.message || "未知错误")}</div>
      <div style="margin-top:10px;"><button class="btn btn-sm" id="st-retry">重试</button></div>
    </div>`;
    $("#st-retry", root).addEventListener("click", () => App.showPage("settings"));
  }
}
async function _renderSettings(root, draftMp = null, focusKey = false, viewCtx = null) {
  const isAdmin = (State.boot.role || "admin") === "admin";
  let mp = draftMp || { providers: [], active_id: "" };
  let userList = viewCtx && Array.isArray(viewCtx.userList) ? viewCtx.userList : null;
  const dirtySources = (viewCtx && viewCtx.dirtySources instanceof Set) ? viewCtx.dirtySources : new Set();
  if (isAdmin) {
    if (!draftMp) {
      try {
        const fetched = await API.get("/api/providers");
        mp = JSON.parse(JSON.stringify(fetched));
      } catch (_e) { mp = { providers: [], active_id: "" }; }
    }
    if (userList === null) {
      try {
        const ur = await API.get("/api/auth/users");
        userList = ur.users || [];
      } catch (_e) { userList = []; }
    }
  } else {
    userList = [];
  }
  const p = State.boot.params;
  const lp = mp.llm_params || { temperature: 0.3, max_tokens: 2048, timeout: 60, stream: false };
  const presets = Array.isArray(mp.presets) ? mp.presets : [];
  const addedIds = new Set((mp.providers || []).map((x) => x.id));
  const edit = (mp.providers || []).find((x) => x.id === (State.mpEditId || mp.active_id)) || (mp.providers || [])[0] || { id: "", name: "", base_url: "", api_key: "", api_format: "", models: [] };
  State.mpEditId = edit.id;
  const isActiveEdit = edit.id === mp.active_id;
  const canDeleteProvider = (mp.providers || []).length > 1;
  const fmtOptions = ["OpenAI 兼容 (/v1/chat/completions)", "Anthropic Messages (/v1/messages)"];
/* 下拉只显示短名，option 的 value 仍是整串：backend/server.py:1541 用 `"Anthropic" in api_format`
   判分支、model_config_service.py:27 的默认值也是整串，所以改的是显示不是契约。
   整串留在 title 上，端点路径单独用一行 hint 显示——原来 223px 的串塞进 ~174px 的轨道，
   被裁成 "OpenAI 兼"，等于把用户唯一能核对接口形态的信息裁掉了。 */
const FMT_SHORT = {
  "OpenAI 兼容 (/v1/chat/completions)": "OpenAI 兼容",
  "Anthropic Messages (/v1/messages)": "Anthropic Messages",
};
const fmtShort = (f) => FMT_SHORT[f] || f;
const fmtPath = (f) => { const m = /\(([^)]+)\)/.exec(String(f || "")); return m ? m[1] : ""; };
  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1 class="large-title">系统设置</h1>
      </div>
    </div>
    <div class="settings-layout">
      <div class="set-body">
        <div class="set-toolbar">
          <select id="mp-sel" class="mp-sel" aria-label="选择供应商">${mp.providers.map((pr) => `<option value="${esc(pr.id)}" ${pr.id === edit.id ? "selected" : ""}>${esc(pr.name || "未命名")}${pr.id === mp.active_id ? " · 当前" : ""}</option>`).join("")}</select>
          <button class="btn" id="mp-add">${ico("plus")} 添加供应商</button>
          <span class="op-spacer"></span>
          <button class="btn" id="mp-test">${ico("plug")} 测试连接</button>
          <button class="btn" id="mp-set-active" ${isActiveEdit ? "disabled" : ""}>${isActiveEdit ? "当前使用中" : "设为当前使用"}</button>
          <button class="btn btn-primary" id="mp-save">${ico("save")} 保存修改</button>
          <button class="btn btn-danger-ghost" id="mp-del" ${canDeleteProvider ? "" : "disabled"} title="${canDeleteProvider ? "删除该供应商" : "至少保留一个模型供应商"}" aria-label="删除该供应商">${ico("trash")}</button>
        </div>
        ${presets.length ? `<div class="mp-presets" aria-label="快捷预设">
          <span class="mp-presets-lbl">预设</span>
          ${presets.map((pr) => {
            const added = addedIds.has(pr.id);
            const active = pr.id === mp.active_id;
            const cls = active ? "is-active" : (added ? "is-added" : "");
            const tip = active ? "当前使用中，点击查看" : (added ? "已添加，点击切换编辑" : "点击一键填入参数");
            return `<button type="button" class="mp-preset-chip ${cls}" data-preset="${esc(pr.id)}" title="${esc(tip)}">${esc(pr.name)}</button>`;
          }).join("")}
        </div>` : ""}

        <div class="mp-grid3">
          <div class="mp-col">
            <div class="panel-card">
              <div class="panel-title">供应商连接</div>
              <div class="mp-name-url">
                <div class="field"><label for="mp-name">名称</label><input type="text" id="mp-name" aria-label="供应商名称" value="${esc(edit.name || "")}" placeholder="如：智谱 GLM"></div>
                <div class="field"><label for="mp-base">Base URL</label><input type="text" id="mp-base" aria-label="Base URL" value="${esc(edit.base_url || "")}" placeholder="https://api.example.com/v1"></div>
              </div>
              <div class="mp-duo" style="margin-top:12px;">
                <div class="field"><label for="mp-key">API Key</label>
                  <div class="pw-wrap"><input type="password" id="mp-key" aria-label="API Key" value="" placeholder="${edit.has_key ? "留空保持不变" : "sk-..."}"><button type="button" class="pw-eye" id="mp-eye" title="显示/隐藏" aria-label="显示或隐藏 API Key">${ico("eye")}</button></div>
                  <div class="field-hint" id="mp-key-hint">${edit.has_key ? "已配置 " + esc(edit.api_key_masked || "****") : "未配置"}</div></div>
                <div class="field"><label for="mp-fmt">接口格式</label>
                  <select id="mp-fmt" aria-label="接口格式">${fmtOptions.map((f) => `<option value="${esc(f)}" title="${esc(f)}" ${f === edit.api_format ? "selected" : ""}>${esc(fmtShort(f))}</option>`).join("")}</select>
                  <div class="field-hint">${esc(fmtPath(edit.api_format) || "")}</div></div>
              </div>
              <div class="field" style="margin-top:12px;width:calc(50% - 5px);min-width:140px;"><label for="lp-timeout">超时 (秒)</label><input type="number" id="lp-timeout" aria-label="请求超时秒数" min="5" max="180" step="5" value="${lp.timeout}"></div>
            </div>
          </div>

          <div class="mp-col">
            <div class="panel-card">
              <div class="panel-title">模型列表</div>
              <div id="mp-models" class="mp-model-list">
                ${(edit.models || []).map((m) => {
                  const enabled = (edit.enabled_models || edit.models || []).includes(m);
                  return `<div class="mp-model-row">
                    <span>${ico("box")} ${esc(m)}</span>
                    <label class="switch"><input type="checkbox" data-model="${esc(m)}" aria-label="启用模型 ${esc(m)}" ${enabled ? "checked" : ""}><span class="track"></span></label></div>`;
                }).join("")}
              </div>
              <div style="display:flex;gap:8px;margin-top:10px;align-items:center;">
                <input type="text" id="mp-new-model" aria-label="新增模型名称" class="input" placeholder="如：glm-4.7" style="flex:1 1 120px;min-width:0;">
                <button class="btn btn-sm" id="mp-add-model">${ico("plus")} 添加模型</button>
              </div>
            </div>
            <div class="panel-card">
              <div class="panel-title">推理参数</div>
              <div class="mp-infer-row">
                <div class="field" style="flex:1 1 160px;">
                  <label for="lp-temp" style="display:flex;justify-content:space-between;"><span>温度</span><b class="num" id="lp-tv">${lp.temperature}</b></label>
                  <div class="range-box"><input type="range" id="lp-temp" aria-label="推理温度" min="0" max="1" step="0.05" value="${lp.temperature}"></div>
                </div>
                <div class="field" style="width:128px;"><label for="lp-tok">最大 Tokens</label><input type="number" id="lp-tok" aria-label="最大 Tokens" min="128" max="8192" step="128" value="${lp.max_tokens}"></div>
                <label class="switch-inline" for="lp-stream" title="开启后逐字流式返回"><span>流式</span><label class="switch"><input type="checkbox" id="lp-stream" aria-label="流式输出" ${lp.stream ? "checked" : ""}><span class="track"></span></label></label>
                <button class="btn btn-sm" id="lp-save">${ico("save")} 保存</button>
              </div>
            </div>
          </div>
        </div>

        <div class="set-bottom-grid">
          <div class="panel-card">
            <div class="panel-title" style="justify-content:space-between;margin-bottom:12px;">
              <span style="display:inline-flex;align-items:center;gap:7px;">${ico("money")} 站点与电价</span>
              <span style="display:inline-flex;gap:8px;align-items:center;">
                <span id="save-cfg-msg" class="caption" style="margin:0;"></span>
                <button class="btn btn-sm" id="btn-save-cfg">${ico("save")} 保存电价</button>
              </span>
            </div>
            <div class="price-inputs-4">
              <div class="field"><label for="price-peak">尖峰</label><input type="number" id="price-peak" aria-label="尖峰电价" min="0" step="0.00001" value="${p.price_peak}"></div>
              <div class="field"><label for="price-high">高峰</label><input type="number" id="price-high" aria-label="高峰电价" min="0" step="0.00001" value="${p.price_high}"></div>
              <div class="field"><label for="price-flat">平段</label><input type="number" id="price-flat" aria-label="平段电价" min="0" step="0.00001" value="${p.price_flat}"></div>
              <div class="field"><label for="price-valley">低谷</label><input type="number" id="price-valley" aria-label="低谷电价" min="0" step="0.00001" value="${p.price_valley}"></div>
            </div>
            <div class="pp-grid2">
              ${(engineCfg().price_periods || []).map((pp) => `<div class="pp-chip"><span class="status-tag ${esc(pp.cls)}">${esc(pp.name)}</span><span class="num pp-hrs">${esc(pp.hours)}</span></div>`).join("")}
            </div>
            <div class="site-meta-row">
              <div class="ro-chip"><span>效率</span><b class="num">${thermalVal("efficiency_pct", "%")}</b></div>
              <div class="ro-chip"><span>热容</span><b class="num">${thermalVal("capacity_kj_k", " kJ/K")}</b></div>
              <div class="ro-chip"><span>热阻</span><b class="num">${thermalVal("resistance_k_w", " K/W")}</b></div>
              <div class="ro-chip"><span>内阻</span><b class="num">${thermalVal("internal_resistance_mohm", " mΩ")}</b></div>
            </div>
            <div class="eng-inline-row">
              <span class="metric-label" style="font-size:12.5px;">编排引擎</span>
              <div class="subtabs" style="margin:0;">
                <button class="subtab ${p.orchestrator === "LangGraph" ? "active" : ""}" id="eng-lg" type="button">${ico("hexagon")} LangGraph</button>
                <button class="subtab ${p.orchestrator === "Python" || p.orchestrator === "纯Python" ? "active" : ""}" id="eng-py" type="button">${ico("code")} 纯 Python</button>
              </div>
            </div>
          </div>

          <div class="panel-card">
            <div class="panel-title" style="margin-bottom:4px;">${ico("palette")} 外观与偏好</div>
            <div class="caption" style="margin:0 0 12px;">浅色 Arco Pro 风格，深色 BlockPulse 风格，切换即时生效，图表自动跟随</div>
            <div class="theme-cards">
              <button type="button" class="theme-card ${State.theme === "light" ? "sel" : ""}" data-th="light">
                <span class="tc-check">${ico("check")}</span>
                <span class="tc-preview tc-light" aria-hidden="true"><i class="tp-side"></i><i class="tp-main"><i class="tp-bar"></i><i class="tp-chart"></i><i class="tp-btn"></i></i></span>
                <b>${ico("sun")} 浅色</b>
              </button>
              <button type="button" class="theme-card ${State.theme === "dark" ? "sel" : ""}" data-th="dark">
                <span class="tc-check">${ico("check")}</span>
                <span class="tc-preview tc-dark" aria-hidden="true"><i class="tp-side"></i><i class="tp-main"><i class="tp-bar"></i><i class="tp-chart"></i><i class="tp-btn"></i></i></span>
                <b>${ico("moon")} 深色</b>
              </button>
            </div>
            <div class="pref-grid" style="margin-top:12px;">
              <div class="pref-tile">
                <label class="pt" for="pref-sys">跟随系统</label>
                <label class="switch"><input type="checkbox" id="pref-sys" aria-label="跟随系统主题"><span class="track"></span></label>
              </div>
              <div class="pref-tile">
                <label class="pt" for="pref-anim">界面动画</label>
                <label class="switch"><input type="checkbox" id="pref-anim" aria-label="界面动画"><span class="track"></span></label>
              </div>
              <div class="pref-tile">
                <label class="pt" for="pref-sb">侧栏默认收起</label>
                <label class="switch"><input type="checkbox" id="pref-sb" aria-label="侧栏默认收起"><span class="track"></span></label>
              </div>
              <div class="pref-tile">
                <label class="pt" for="pref-compact">紧凑模式</label>
                <label class="switch"><input type="checkbox" id="pref-compact" aria-label="紧凑模式"><span class="track"></span></label>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  `;

  // v4.0 设置页脏状态提示条（macOS Settings 未保存变更 -> 放弃 / 保存）
  const dirtyBar = document.createElement("div");
  dirtyBar.id = "settings-dirty-bar";
  dirtyBar.className = "dirty-bar";
  dirtyBar.style.display = dirtySources.size ? "flex" : "none";
  dirtyBar.innerHTML = `<span>${ico("info")} 检测到未保存的参数变更</span>`
    + `<div style="display:flex;gap:8px;"><button class="btn btn-sm" id="st-dirty-discard">放弃</button>`
    + `<button class="btn btn-sm btn-primary" id="st-dirty-save">保存并生效</button></div>`;
  root.prepend(dirtyBar);
  const syncDirtyBar = () => {
    dirtyBar.style.display = dirtySources.size ? "flex" : "none";
  };
  const markDirty = (source) => {
    dirtySources.add(source);
    syncDirtyBar();
  };

  const collectLlmParams = () => ({
    ...(mp.llm_params || {}),
    temperature: Number($("#lp-temp", root).value),
    max_tokens: Number($("#lp-tok", root).value),
    timeout: Number($("#lp-timeout", root).value),
    stream: $("#lp-stream", root).checked,
  });
  const collectEdit = () => {
    const enabled = $$("#mp-models input[type=checkbox]", root).filter((c) => c.checked).map((c) => c.dataset.model);
    return {
      ...edit,
      name: $("#mp-name", root).value.trim() || edit.name,
      base_url: $("#mp-base", root).value.trim(),
      api_key: $("#mp-key", root).value.trim() || edit.api_key || "",
      api_format: $("#mp-fmt", root).value,
      enabled_models: enabled,
    };
  };
  const buildProviderSavePayload = () => {
    Object.assign(edit, collectEdit());
    const nextLlm = collectLlmParams();
    return { ...mp, llm_params: nextLlm };
  };
  const refreshProviderUI = (selId, opts = {}) => {
    mp.llm_params = collectLlmParams();
    State.mpEditId = selId;
    _renderSettings(root, mp, Boolean(opts.focusKey), { userList, dirtySources });
  };
  if (focusKey) {
    requestAnimationFrame(() => { const k = $("#mp-key", root); if (k) k.focus(); });
  }
  $("#mp-sel", root).addEventListener("change", (e) => {
    Object.assign(edit, collectEdit());
    refreshProviderUI(e.target.value);
  });
  $$(".mp-preset-chip", root).forEach((btn) => {
    btn.addEventListener("click", () => {
      const pid = btn.dataset.preset;
      const preset = presets.find((x) => x.id === pid);
      if (!preset) return;
      Object.assign(edit, collectEdit());
      if (mp.providers.some((x) => x.id === pid)) {
        refreshProviderUI(pid);
        return;
      }
      if (mp.providers.length >= 20) {
        toast("供应商数量已达上限（20）", "err");
        return;
      }
      const presetModels = [...(preset.models || [])];
      mp.providers.push({
        id: preset.id,
        name: preset.name,
        base_url: preset.base_url,
        api_key: "",
        api_format: preset.api_format || fmtOptions[0],
        models: presetModels,
        enabled_models: [...presetModels],
      });
      markDirty("llm");
      toast(`已填入 ${preset.name}，填写 API Key 后点「保存修改」`, "ok");
      refreshProviderUI(pid, { focusKey: true });
    });
  });
  $("#mp-add", root).addEventListener("click", () => {
    if (mp.providers.length >= 20) {
      toast("供应商数量已达上限（20）", "err");
      return;
    }
    Object.assign(edit, collectEdit());
    const nid = "custom-" + Math.random().toString(16).slice(2, 10);
    mp.providers.push({
      id: nid,
      name: "新供应商",
      base_url: "",
      api_key: "",
      api_format: fmtOptions[0],
      models: [],
      enabled_models: [],
      has_key: false,
      api_key_masked: "",
    });
    markDirty("llm");
    toast("已新增供应商草稿，填写信息后点击「保存修改」生效", "ok");
    refreshProviderUI(nid, { focusKey: true });
  });
  $("#mp-add-model", root).addEventListener("click", () => {
    Object.assign(edit, collectEdit());
    const nmInput = $("#mp-new-model", root);
    const nm = nmInput.value.trim();
    if (!nm) {
      toast("请输入模型名称", "err");
      return;
    }
    edit.models = Array.isArray(edit.models) ? edit.models : [];
    if (edit.models.includes(nm)) {
      toast("该模型已存在", "err");
      return;
    }
    edit.models.push(nm);
    edit.enabled_models = Array.from(new Set([...(edit.enabled_models || []), nm]));
    nmInput.value = "";
    markDirty("llm");
    refreshProviderUI(edit.id);
  });
  $("#mp-test", root).addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    const prov = collectEdit();
    Object.assign(edit, prov);
    try {
      const r = await API.post("/api/providers/test", { provider: prov });
      toast(r.msg, r.ok ? "ok" : "err");
    } catch (err) {
      toast("连接测试失败：" + (err.message || "服务暂不可用"), "err");
    } finally {
      btn.disabled = false;
    }
  });
  $("#mp-set-active", root).addEventListener("click", async () => {
    const prevActive = mp.active_id;
    try {
      const payload = buildProviderSavePayload();
      payload.active_id = edit.id;
      await API.post("/api/providers/save", { state: payload });
      mp.active_id = edit.id;
      mp.llm_params = payload.llm_params;
      dirtySources.delete("llm");
      syncDirtyBar();
      toast(`当前使用：${edit.name}`, "ok");
      App.refreshAgentCard();
      App.renderPage("settings", true);
    } catch (err) {
      mp.active_id = prevActive;
      toast("切换供应商失败：" + (err.message || "服务暂不可用"), "err");
    }
  });
  const saveProvidersAndLlm = async () => {
    const payload = buildProviderSavePayload();
    await API.post("/api/providers/save", { state: payload });
    mp.llm_params = payload.llm_params;
    dirtySources.delete("llm");
    syncDirtyBar();
  };
  $("#mp-save", root).addEventListener("click", async () => {
    try {
      await saveProvidersAndLlm();
      toast("供应商配置已保存", "ok");
      App.refreshAgentCard();
      App.renderPage("settings", true);
    } catch (err) {
      toast("保存供应商配置失败：" + (err.message || "服务暂不可用"), "err");
    }
  });
  $("#mp-del", root).addEventListener("click", async () => {
    if (mp.providers.length <= 1) {
      toast("至少保留一个模型供应商，请先添加新供应商后再删除", "err");
      return;
    }
    const targetName = edit.name || edit.id || "该供应商";
    const confirmed = await uiConfirm(`确认删除供应商「${targetName}」？此操作立即生效且不可撤销。`);
    if (!confirmed) return;
    const nextProviders = mp.providers.filter((x) => x.id !== edit.id);
    const nextActive = mp.active_id === edit.id ? nextProviders[0].id : mp.active_id;
    const payload = { ...mp, providers: nextProviders, active_id: nextActive, llm_params: collectLlmParams() };
    try {
      await API.post("/api/providers/save", { state: payload });
      mp.providers = nextProviders;
      mp.active_id = nextActive;
      dirtySources.delete("llm");
      syncDirtyBar();
      toast("供应商已删除", "ok");
      State.mpEditId = mp.active_id;
      App.refreshAgentCard();
      App.renderPage("settings", true);
    } catch (err) {
      toast("删除供应商失败：" + (err.message || "服务暂不可用"), "err");
    }
  });
  $("#lp-temp", root).addEventListener("input", (e) => {
    $("#lp-tv", root).textContent = e.target.value;
  });
  /* API Key 显示/隐藏切换 */
  $("#mp-eye", root).addEventListener("click", () => {
    const inp = $("#mp-key", root);
    const show = inp.type === "password";
    inp.type = show ? "text" : "password";
    $("#mp-eye", root).innerHTML = show ? ico("eyeOff") : ico("eye");
  });
  /* 流式输出开关：即时生效，失败时同步回滚 DOM 与内存状态 */
  $("#lp-stream", root).addEventListener("change", async (e) => {
    const el = e.target;
    const newVal = Boolean(el.checked);
    const oldVal = !newVal;
    const prevLlm = { ...(mp.llm_params || {}) };
    const nextLlm = { ...collectLlmParams(), stream: newVal };
    mp.llm_params = nextLlm;
    try {
      await API.post("/api/providers/save", { state: mp });
      toast(newVal ? "已开启流式输出（对话逐字返回）" : "已关闭流式输出（整段返回）", "ok");
    } catch (err) {
      el.checked = oldVal;
      mp.llm_params = { ...prevLlm, stream: oldVal };
      toast("保存失败：" + (err.message || "服务暂不可用"), "err");
    }
  });
  $("#lp-save", root).addEventListener("click", async () => {
    try {
      await saveProvidersAndLlm();
      toast("推理参数已保存", "ok");
    } catch (err) {
      toast("保存推理参数失败：" + (err.message || "服务暂不可用"), "err");
    }
  });
  // 配置保存/恢复
  const saveScheduleParams = async () => {
    await collectSettingsParams(root);
    const r = await API.post("/api/settings/save");
    $("#save-cfg-msg", root).innerHTML = ico("check") + " " + esc(r.msg);
    dirtySources.delete("schedule");
    syncDirtyBar();
  };
  $("#btn-save-cfg", root).addEventListener("click", async () => {
    try {
      await saveScheduleParams();
      toast("配置已保存", "ok");
    } catch (err) {
      toast("保存配置失败：" + (err.message || "服务暂不可用"), "err");
    }
  });
  const setBody = $(".set-body", root);
  if (setBody) {
    setBody.addEventListener("input", (ev) => {
      const id = (ev.target && ev.target.id) || "";
      if (/^price-/.test(id)) markDirty("schedule");
      else if (/^(lp-|mp-)/.test(id) && id !== "mp-new-model") markDirty("llm");
    });
    setBody.addEventListener("change", (ev) => {
      const t = ev.target;
      const id = (t && t.id) || "";
      if (id === "mp-fmt") markDirty("llm");
      else if (t && t.matches && t.matches("#mp-models input[type=checkbox]")) markDirty("llm");
    });
  }
  $("#st-dirty-discard", root).addEventListener("click", () => {
    dirtySources.clear();
    App.renderPage("settings", true);
  });
  $("#st-dirty-save", root).addEventListener("click", async () => {
    const tasks = [];
    if (dirtySources.has("schedule")) tasks.push(saveScheduleParams());
    if (dirtySources.has("llm")) tasks.push(saveProvidersAndLlm());
    if (!tasks.length) {
      syncDirtyBar();
      return;
    }
    try {
      await Promise.all(tasks);
      syncDirtyBar();
      toast("配置已保存", "ok");
      App.refreshAgentCard();
    } catch (err) {
      syncDirtyBar();
      toast("保存失败：" + (err.message || "服务暂不可用"), "err");
    }
  });
  // 主题
  /* 外观主题卡片 + 外观偏好开关 */
  $$(".theme-card", root).forEach((c) => c.addEventListener("click", () => App.setTheme(c.dataset.th)));
  const prefSys = $("#pref-sys", root);
  prefSys.checked = !localStorage.getItem("theme");
  prefSys.addEventListener("change", () => {
    if (prefSys.checked) {
      localStorage.setItem("theme_follow", "1");
      localStorage.removeItem("theme");
      const dark = window.matchMedia("(prefers-color-scheme: dark)").matches;
      App.setTheme(dark ? "dark" : "light");
      toast("已跟随系统主题", "ok");
    } else {
      localStorage.setItem("theme_follow", "0");
      localStorage.setItem("theme", State.theme);
      toast("已改为手动选择主题", "ok");
    }
  });
  const prefAnim = $("#pref-anim", root);
  prefAnim.checked = localStorage.getItem("anim") !== "0";
  prefAnim.addEventListener("change", () => {
    const on = prefAnim.checked;
    document.documentElement.classList.toggle("no-anim", !on);
    localStorage.setItem("anim", on ? "1" : "0");
    toast(on ? "界面动画已开启" : "界面动画已关闭", "ok");
  });
  const prefSb = $("#pref-sb", root);
  prefSb.checked = localStorage.getItem("sb_default") === "1";
  prefSb.addEventListener("change", () => {
    localStorage.setItem("sb_default", prefSb.checked ? "1" : "0");
    toast(prefSb.checked ? "下次打开页面时侧栏将默认收起" : "下次打开页面时侧栏默认展开", "ok");
  });
  const prefCp = $("#pref-compact", root);
  prefCp.checked = localStorage.getItem("compact") === "1";
  prefCp.addEventListener("change", () => {
    document.documentElement.classList.toggle("compact", prefCp.checked);
    localStorage.setItem("compact", prefCp.checked ? "1" : "0");
    // 紧凑模式改的是全局间距，图表容器高度跟着变；有 ResizeObserver 时它自己会跟
    if (!hasChartObserver()) setTimeout(reflowCharts, 300);
    toast(prefCp.checked ? "已切换为紧凑模式" : "已恢复标准间距", "ok");
  });
  // 编排引擎
  $("#eng-lg", root).addEventListener("click", async () => {
    await API.post("/api/params", { orchestrator: "LangGraph", clear_cache: true });
    State.boot.params.orchestrator = "LangGraph"; App.renderPage("settings", true);
  });
  $("#eng-py", root).addEventListener("click", async () => {
    await API.post("/api/params", { orchestrator: "Python", clear_cache: true });
    State.boot.params.orchestrator = "Python"; App.renderPage("settings", true);
  });
  // 紧凑单行会话与 RBAC 账户条
  const roleBox = document.createElement("div");
  roleBox.className = "panel-card rbac-bar";
  roleBox.innerHTML = `<div class="rbac-info">`
    + `<span class="rbac-title">${ico("shield")} <b>${esc(State.boot.username || "admin")}</b> <span class="status-tag st-ok">${esc(State.boot.role || "admin")}</span></span>`
    + (isAdmin
      ? `<span class="rbac-users">${userList.map((u) => `<code>${esc(u.username)}</code>(${esc(u.role)})`).join("、") || "仅主管理员"}</span>`
      : `<span class="rbac-users">只读 / 受 RBAC 保护</span>`)
    + `</div>`
    + (isAdmin
      ? `<div class="rbac-form">`
        + `<input id="u-name" aria-label="用户名" class="input" placeholder="用户名" style="width:120px;">`
        + `<input id="u-pwd" aria-label="口令" class="input" type="password" placeholder="口令(≥8位)" style="width:128px;">`
        + `<select id="u-role" aria-label="账户角色" class="input" style="width:108px;"><option value="viewer">viewer</option><option value="operator">operator</option><option value="admin">admin</option></select>`
        + `<button class="btn btn-sm" id="u-add">${ico("plus")} 添加/更新</button>`
        + `<span id="u-msg" style="color:var(--text-3);font-size:12px;"></span></div>`
      : ``);
  (root.querySelector(".set-body") || root).appendChild(roleBox);
  const uAdd = $("#u-add", root);
  if (uAdd) uAdd.addEventListener("click", async () => {
    const msg = $("#u-msg", root);
    try {
      await API.post("/api/auth/users", {
        username: $("#u-name", root).value.trim(),
        password: $("#u-pwd", root).value,
        role: $("#u-role", root).value,
      });
      toast("账户已保存", "ok");
      App.renderPage("settings", true);
    } catch (e) {
      msg.textContent = e.message || "保存失败";
    }
  });
}

/* 收集设置页电价参数（高频调度参数已归位至「充放电调度」页） */
async function collectSettingsParams(root) {
  const g = (id) => $(id, root);
  const payload = {
    price_peak: Number(g("#price-peak").value),
    price_high: Number(g("#price-high").value),
    price_flat: Number(g("#price-flat").value),
    price_valley: Number(g("#price-valley").value),
  };
  await API.post("/api/params", payload);
  Object.assign(State.boot.params, payload);
}

/* ================= 运行追溯：/api/traces 的只读视图 ================= */
const TRACE_KIND = {
  solve: "调度求解", explain: "决策解释", chat: "对话",
  chat_stream: "对话（流式）", param_search: "约束寻优",
};
let _traceSeq = 0;

function _traceTag(st) {
  const s = String(st || "");
  if (s === "ok") return '<span class="status-tag st-ok">正常</span>';
  if (s === "running") return '<span class="status-tag st-info">进行中</span>';
  if (s.indexOf("degraded") === 0) return '<span class="status-tag st-warn">降级</span>';
  // 客户端提前断开 SSE / 请求任务被取消：既不是报错也不是"还在跑"，得单列一档
  if (s.indexOf("aborted") === 0) return '<span class="status-tag st-warn">中断</span>';
  return `<span class="status-tag st-danger">${esc(s || "未知")}</span>`;
}

function _fmtMs(v) {
  const n = Number(v) || 0;
  return n >= 1000 ? (n / 1000).toFixed(2) + " s" : n.toFixed(1) + " ms";
}

function _traceAttrs(obj) {
  return Object.entries(obj || {}).map(([k, v]) =>
    `<span class="tag tag-neutral" style="margin:0 4px 4px 0;">${esc(k)}=${
      esc(Array.isArray(v) ? v.join(",") : String(v))}</span>`).join("");
}

function _traceLevelNote(level) {
  const lv = String(level || "basic");
  if (lv === "off") return "追溯当前为 <b>off</b>，页面自然没有任何记录。";
  if (lv === "full") return "追溯当前为 <b>full</b>：事件里带文本内容，本页会直接显示出来。";
  return "追溯当前为 <b>basic</b>（默认）：只记耗时、长度与状态，"
    + "<b>不记问题原文与回答文本</b>——对话里可能出现你上传的负荷数据，所以默认不落盘、也不上页面。";
}

async function renderTraces(root) {
  const seq = ++_traceSeq;
  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1 class="large-title">运行追溯</h1>
      </div>
    </div>
    <div class="empty-state"><div class="ico">${ico("clock")}</div><div class="t">加载中…</div></div>`;
  let data;
  try {
    data = await API.get("/api/traces?limit=50");
  } catch (e) {
    if (seq !== _traceSeq) return;
    if (e && e.status === 401) return;
    root.innerHTML = `
      <div class="page-header">
        <div>
          <h1 class="large-title">运行追溯</h1>
        </div>
      </div>
      <div class="empty-state"><div class="ico">${ico("warn")}</div><div class="t">追溯接口读取失败</div>
        <div class="d">${esc(e.message || "未知错误")}</div>
        <div style="margin-top:10px;"><button class="btn btn-sm" id="tr-retry">重试</button></div></div>`;
    $("#tr-retry", root).addEventListener("click", () => App.showPage("traces"));
    return;
  }
  if (seq !== _traceSeq) return;
  const runs = data.runs || [];
  const meta = data.meta || {};
  const cap = Number(meta.capacity) || 0;
  const degraded = runs.filter((r) => r.status !== "ok" && r.status !== "running").length;
  const slowest = runs.reduce((a, r) => Math.max(a, Number(r.duration_ms) || 0), 0);

  const activeTraceTab = (State.routeQuery && State.routeQuery.tab === "ops") ? "ops" : "trace";
  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1 class="large-title">运行追溯</h1>
      </div>
    </div>

    <div class="subtabs" id="tr-subtabs">
      <button class="subtab ${activeTraceTab === "trace" ? "active" : ""}" data-t="trace">${ico("receipt")} 链路追溯</button>
      <button class="subtab ${activeTraceTab === "ops" ? "active" : ""}" data-t="ops">${ico("bars")} 运维校验与寻优</button>
    </div>

    <div class="tabpane ${activeTraceTab === "trace" ? "active" : ""}" data-t="trace">
    <div class="grid grid-4" style="margin-top:12px;">
      <div class="kpi-card"><div class="kpi-label">内存环形里的运行</div>
        <div class="kpi-value num">${runs.length}</div>
        <div class="kpi-sub">环形容量 ${cap} 次，重启即清空</div></div>
      <div class="kpi-card"><div class="kpi-label">非正常结束</div>
        <div class="kpi-value num">${degraded}</div>
        <div class="kpi-sub">含降级与报错两类</div></div>
      <div class="kpi-card"><div class="kpi-label">最慢一次运行</div>
        <div class="kpi-value num">${_fmtMs(slowest)}</div>
        <div class="kpi-sub">整轮墙钟时间，不是单环节</div></div>
      <div class="kpi-card"><div class="kpi-label">脱敏级别</div>
        <div class="kpi-value" style="font-size:20px;">${esc(String(meta.level || "basic"))}</div>
        <div class="kpi-sub">由 <code>ENERGY_TRACE_LEVEL</code> 决定</div></div>
    </div>

    <div class="panel-card" style="margin-top:14px;font-size:12.5px;line-height:1.8;">
      ${_traceLevelNote(meta.level)}<br>
      本页只显示<b>本进程内存</b>里保留的最近运行；更早的记录在
      <code>logs/traces/trace-YYYYMMDD.jsonl</code>，接口不提供读历史文件的能力。
    </div>

    <div class="section-title">${ico("receipt")} 最近运行（点一行看事件序列）</div>
    ${runs.length ? `
    <div class="table-wrap"><table class="dtable">
      <thead><tr><th scope="col">开始时间</th><th scope="col">类型</th>
        <th style="text-align:center;">状态</th><th class="r">整轮耗时</th>
        <th class="r">环节数</th><th class="r">异常</th><th scope="col">最慢环节</th></tr></thead>
      <tbody>${runs.map((r) => `
        <tr data-run="${esc(r.run_id)}" style="cursor:pointer;">
          <td class="num">${esc(String(r.started_at || "").replace("T", " ").slice(0, 19))}</td>
          <td>${esc(TRACE_KIND[r.kind] || r.kind)}</td>
          <td style="text-align:center;">${_traceTag(r.status)}</td>
          <td class="r num" style="white-space:nowrap;">${_fmtMs(r.duration_ms)}</td>
          <td class="r num">${Number(r.n_spans) || 0}</td>
          <td class="r num" style="color:${r.errors ? "var(--danger)" : "var(--text-3)"};">${Number(r.errors) || 0}</td>
          <td>${esc(r.slowest_span || "—")}${r.slowest_span ? ` <span class="num" style="color:var(--text-3);">(${_fmtMs(r.slowest_ms)})</span>` : ""}</td>
        </tr>`).join("")}</tbody>
    </table></div>` : `
    <div class="empty-state"><div class="ico">${ico("archive")}</div><div class="t">还没有运行记录</div>
      <div class="d">去「数据总览」点一次重新调度，或打开右侧对话问一句，回来这里就有了。</div></div>`}

    <div id="tr-detail"></div>
    </div>

    <div class="tabpane ${activeTraceTab === "ops" ? "active" : ""}" data-t="ops">
    <div class="section-title" style="margin-top:12px;">${ico("bars")} 实用化进阶引擎</div>
    <div class="grid grid-2" style="gap:14px;">
      <div class="panel-card" id="v22-demand-card">
        <div style="font-weight:600;margin-bottom:8px;">${ico("sliders")} 月度需量联合优化 & DR CBL 结算</div>
        <div style="display:grid;gap:8px;font-size:12.5px;">
          <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
            <input type="checkbox" id="v22-opt-md" ${State.boot?.params?.optimize_demand_charge ? "checked" : ""}>
            启用月度最大需量（MD）凸线性化联合优化
          </label>
          <label style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
            <span>本月已发生峰值 (kW)</span>
            <input type="number" id="v22-mtd-peak" min="0" step="10" class="input" style="width:140px;"
              value="${esc(String(State.boot?.params?.month_to_date_peak_kw ?? 0))}">
          </label>
          <label style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
            <span>DR 结算口径</span>
            <select id="v22-dr-mode" class="input" style="width:170px;">
              <option value="delta_power" ${(State.boot?.params?.dr_settlement_mode || "delta_power") === "delta_power" ? "selected" : ""}>增量功率口径（默认）</option>
              <option value="cbl" ${State.boot?.params?.dr_settlement_mode === "cbl" ? "selected" : ""}>CBL High 5 of 10</option>
            </select>
          </label>
          <div style="display:flex;align-items:center;gap:10px;margin-top:4px;">
            <button class="btn btn-sm" id="v22-save-params">${ico("check")} 保存并失效缓存</button>
            <span id="v22-save-msg" style="color:var(--text-3);font-size:12px;"></span>
          </div>
        </div>
      </div>

      <div class="panel-card" id="v22-audit-card">
        <div style="font-weight:600;margin-bottom:8px;">${ico("shield")} 链式哈希审计与就绪探针</div>
        <div style="font-size:12.5px;color:var(--text-2);line-height:1.7;">
          SQLite WAL 审计链实时校验（<code>GET /api/audit/verify</code> + <code>/api/readyz</code>）。
        </div>
        <div style="display:flex;align-items:center;gap:10px;margin-top:10px;">
          <button class="btn btn-sm" id="v22-verify-audit">${ico("search")} 立即核验</button>
          <span id="v22-audit-badge" class="status-tag st-info">未核验</span>
        </div>
        <div id="v22-audit-out" style="margin-top:10px;font-size:12px;color:var(--text-2);"></div>
      </div>
    </div>

    <div class="grid grid-2" style="gap:14px;margin-top:14px;">
      <div class="panel-card" id="v22-mpc-card">
        <div style="font-weight:600;margin-bottom:8px;">${ico("clock")} 15 min 滚动 MPC 影子回测</div>
        <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:12.5px;">
          <label>视界
            <select id="v22-mpc-h" class="input" style="width:90px;margin-left:4px;">
              <option value="24" selected>24 步</option>
              <option value="48">48 步</option>
              <option value="96">96 步</option>
            </select>
          </label>
          <label style="display:flex;align-items:center;gap:4px;cursor:pointer;">
            <input type="checkbox" id="v22-mpc-md"> 含需量
          </label>
          <button class="btn btn-sm" id="v22-run-mpc">${ico("play")} 运行影子回测</button>
        </div>
        <div id="v22-mpc-out" style="margin-top:10px;font-size:12.5px;color:var(--text-2);">
          默认 <code>mode=shadow</code>，只演练并写入审计留痕，不下发外部设备。
        </div>
      </div>

      <div class="panel-card" id="v22-qf-card">
        <div style="font-weight:600;margin-bottom:8px;">${ico("trend")} 直接多步分位数预测门禁</div>
        <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:12.5px;">
          <button class="btn btn-sm" id="v22-run-qf">${ico("play")} 运行分位数门禁</button>
          <span id="v22-qf-badge" style="color:var(--text-3);font-size:12px;"></span>
        </div>
        <div id="v22-qf-out" style="margin-top:8px;font-size:12px;color:var(--text-2);"></div>
        <div id="v22-qf-chart" style="width:100%;height:210px;margin-top:8px;"></div>
      </div>

      <div class="panel-card" id="v4-override-card" style="grid-column:1 / -1;">
        <div style="font-weight:600;margin-bottom:8px;">${ico("clock")} 运维排班/检修覆盖（确认后写入负荷信念）</div>
        <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:12.5px;">
          <input id="v4-ovr-text" class="input" type="text" style="flex:1;min-width:260px;"
            placeholder="例：2026-12-28 14:30-16:30 检修限负荷 30%">
          <button class="btn btn-sm" id="v4-ovr-parse">${ico("search")} 解析草案</button>
        </div>
        <div id="v4-ovr-preview" style="margin-top:8px;font-size:12.5px;color:var(--text-2);">
          仅生成待确认草案，绝不直接修改 PCS 控制指令。
        </div>
      </div>

      <div class="panel-card" id="v30-search-card" style="grid-column:1 / -1;">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
          <span style="font-weight:600;">${ico("search")} AI 参数寻优试算（需管理员采纳）</span>
          <span id="v30-search-badge" class="status-tag st-ok" style="display:none;"></span>
        </div>
        <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:12.5px;">
          <label>候选步数 <input id="v30-s-steps" type="number" min="1" max="8" value="4" class="input" style="width:68px;margin-left:4px;"></label>
          <button class="btn btn-sm" id="v30-s-run">${ico("play")} 启动限时寻优试算</button>
          <button class="btn btn-sm" id="v30-s-approve" style="display:none;">${ico("check")} 采纳已复验胜出参数</button>
        </div>
        <div id="v30-s-out" style="margin-top:8px;font-size:12.5px;color:var(--text-2);"></div>
      </div>
    </div>
    </div>`;
  bindSubTabs(root);
  $$("#tr-subtabs .subtab", root).forEach((btn) => btn.addEventListener("click", () => {
    const t = btn.getAttribute("data-t");
    const nextHash = t === "ops" ? "#/traces?tab=ops" : "#/traces";
    if (location.hash !== nextHash) history.replaceState(null, "", nextHash);
  }));

  const saveBtn = $("#v22-save-params", root);
  if (saveBtn) saveBtn.addEventListener("click", async () => {
    const msg = $("#v22-save-msg", root);
    const payload = {
      optimize_demand_charge: $("#v22-opt-md", root).checked,
      month_to_date_peak_kw: Math.max(0, Number($("#v22-mtd-peak", root).value) || 0),
      dr_settlement_mode: $("#v22-dr-mode", root).value,
      clear_cache: true,
    };
    try {
      const res = await API.post("/api/params", payload);
      Object.assign(State.boot.params, res.params || payload);
      msg.textContent = "已保存并失效旧缓存";
      toast("进阶参数已保存", "ok");
    } catch (e) {
      msg.textContent = "保存失败：" + (e.message || "未知错误");
    }
  });

  const auditBtn = $("#v22-verify-audit", root);
  if (auditBtn) auditBtn.addEventListener("click", async () => {
    const badge = $("#v22-audit-badge", root);
    const out = $("#v22-audit-out", root);
    badge.textContent = "核验中…";
    try {
      const [av, rz] = await Promise.all([API.get("/api/audit/verify"), API.get("/api/readyz")]);
      badge.className = "status-tag " + (av.ok && rz.ok ? "st-ok" : "st-err");
      badge.textContent = av.ok && rz.ok ? "校验通过" : "异常";
      out.innerHTML = `审计链：<b>${av.ok ? "完整无篡改" : "哈希断裂"}</b>（共 <span class="num">${Number(av.count) || 0}</span> 条）<br>`
        + `就绪探针：<b>${rz.ok ? "READY" : "NOT READY"}</b> · 版本 <code>${esc(String(rz.version || ""))}</code>`;
    } catch (e) {
      badge.className = "status-tag st-err";
      badge.textContent = "请求失败";
      out.textContent = e.message || "未知错误";
    }
  });

  const mpcBtn = $("#v22-run-mpc", root);
  if (mpcBtn) mpcBtn.addEventListener("click", async () => {
    const out = $("#v22-mpc-out", root);
    out.textContent = "正在执行 96 步影子滚动回测…";
    try {
      const r = await API.post("/api/mpc/backtest", {
        horizon_steps: Number($("#v22-mpc-h", root).value) || 24,
        optimize_demand: $("#v22-mpc-md", root).checked,
        compute_attribution: false,
      });
      out.innerHTML = `<div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:4px;">`
        + `<div><span style="color:var(--text-3);">净收益</span><br><b class="num">¥${Number(r.actual_net_yuan).toFixed(2)}</b></div>`
        + `<div><span style="color:var(--text-3);">套利/衰减</span><br><b class="num">¥${Number(r.actual_arb_yuan).toFixed(0)} / ${Number(r.actual_deg_yuan).toFixed(0)}</b></div>`
        + `<div><span style="color:var(--text-3);">最高温</span><br><b class="num">${Number(r.max_temp_c).toFixed(1)} ℃</b></div>`
        + `<div><span style="color:var(--text-3);">月新峰值</span><br><b class="num">${Number(r.new_month_peak_kw).toFixed(0)} kW</b></div>`
        + `<div><span style="color:var(--text-3);">平均耗时</span><br><b class="num">${Number(r.avg_solve_ms).toFixed(1)} ms</b></div>`
        + `<div><span style="color:var(--text-3);">兜底步数</span><br><b class="num">${Number(r.fallback_steps)} / ${Number(r.steps)}</b></div>`
        + `</div>`;
      toast("MPC 影子回测完成", "ok");
    } catch (e) {
      out.textContent = "回测失败：" + (e.message || "未知错误");
    }
  });

  const qfBtn = $("#v22-run-qf", root);
  if (qfBtn) qfBtn.addEventListener("click", async () => {
    const out = $("#v22-qf-out", root);
    const badge = $("#v22-qf-badge", root);
    const chartEl = $("#v22-qf-chart", root);
    badge.textContent = "训练与校验中…";
    try {
      const r = await API.post("/api/forecast/quantile", { val_days: 3 });
      badge.textContent = `选中：${r.model_used}`;
      const dq = r.dataset_quality || {};
      out.innerHTML = `${esc(r.gate_reason || "")}<br>`
        + `数据体检：<b>${dq.ok ? "通过" : "发现异常"}</b>`
        + `（${Number(dq.rows) || 0} 行 · 重复 ${Number(dq.duplicate_timestamps) || 0} · 负值 ${Number(dq.negative_load_rows) || 0} · 步长 ${Number(dq.median_step_min) || 0} min）`;
      const p = chartPalette();
      const hrs = (r.p50_load_kw || []).map((_, i) => `${String(Math.floor(i / 4)).padStart(2, "0")}:${String((i % 4) * 15).padStart(2, "0")}`);
      const band = (r.p90_load_kw || []).map((v, i) => Math.max(0, Number(v) - Number(r.p10_load_kw[i] || 0)));
      mountChart(chartEl, {
        ...chartOption(),
        grid: { left: 12, right: 16, top: 28, bottom: 12, containLabel: true },
        legend: { top: 0, textStyle: { color: p.text, fontSize: 10 } },
        xAxis: axis({ type: "category", data: hrs, axisLabel: { ...AX_TEXT(), interval: 11 } }),
        yAxis: axis({ type: "value", name: "kW", nameTextStyle: { color: p.title, fontSize: 9.5 } }),
        series: [
          { name: "P10", type: "line", stack: "q", data: r.p10_load_kw, symbol: "none", lineStyle: { opacity: 0 }, areaStyle: { opacity: 0 } },
          { name: "P10-P90 区间", type: "line", stack: "q", data: band, symbol: "none", lineStyle: { opacity: 0 }, areaStyle: { color: p.charge, opacity: 0.2 } },
          { name: "P50", type: "line", data: r.p50_load_kw, symbol: "none", lineStyle: { color: p.discharge, width: 1.8 } },
        ],
      });
      toast("分位数预测门禁完成", "ok");
    } catch (e) {
      badge.textContent = "失败";
      out.textContent = "预测失败：" + (e.message || "未知错误");
    }
  });

  const ovrParseBtn = $("#v4-ovr-parse", root);
  if (ovrParseBtn) ovrParseBtn.addEventListener("click", async () => {
    const input = $("#v4-ovr-text", root);
    const box = $("#v4-ovr-preview", root);
    const text = (input && input.value ? input.value : "").trim();
    if (!text) { box.textContent = "请输入排班或检修说明。"; return; }
    ovrParseBtn.disabled = true;
    box.textContent = "正在解析覆盖草案…";
    try {
      const res = await API.post("/api/schedule-override/parse", { text });
      const d = res.draft || {};
      box.innerHTML = `<div style="display:flex;flex-wrap:wrap;gap:12px;align-items:center;padding:8px 10px;`
        + `border:1px solid var(--border);border-radius:8px;background:var(--bg-input);">`
        + `<span>日期：<b>${esc(String(d.date || ""))}</b></span>`
        + `<span>时段：<b class="num">${esc(String(d.start_hour))} - ${esc(String(d.end_hour))} h</b></span>`
        + `<span>负荷系数：<b class="num">${Number(d.load_scale).toFixed(2)}</b></span>`
        + `<span>原因：<b>${esc(String(d.reason || ""))}</b></span>`
        + `<button class="btn btn-sm btn-primary" id="v4-ovr-confirm">${ico("check")} 确认写入</button>`
        + `</div>`;
      const confirmBtn = $("#v4-ovr-confirm", root);
      if (confirmBtn) confirmBtn.addEventListener("click", async () => {
        confirmBtn.disabled = true;
        try {
          const cr = await API.post("/api/schedule-override/confirm", {
            date: d.date,
            start_hour: d.start_hour,
            end_hour: d.end_hour,
            load_scale: d.load_scale,
            reason: d.reason,
            raw_text: d.raw_text || text,
          });
          box.innerHTML = `<span class="status-tag st-ok">已写入</span> `
            + `共 <b class="num">${Number(cr.slots_written) || 0}</b> 个 15 min 槽位 · `
            + `操作人 <b>${esc(String(cr.actor || ""))}</b>`;
          toast("排班/检修覆盖已写入信念库", "ok");
        } catch (ce) {
          confirmBtn.disabled = false;
          toast("确认写入失败：" + (ce.message || "未知错误"), "err");
        }
      });
    } catch (e) {
      box.textContent = "解析失败：" + (e.message || "未知错误");
    } finally {
      ovrParseBtn.disabled = false;
    }
  });

  const sBtn = $("#v30-s-run", root);
  const sApprove = $("#v30-s-approve", root);
  let _winnerParams = null;
  if (sBtn) sBtn.addEventListener("click", async () => {
    const out = $("#v30-s-out", root);
    const badge = $("#v30-search-badge", root);
    sBtn.disabled = true;
    sApprove.style.display = "none";
    out.textContent = "正在执行候选提案与独立复验…";
    try {
      const r = await API.post("/api/search/run", {
        max_steps: Number($("#v30-s-steps", root).value) || 4,
        search_steps: 24,
        verify_steps: 96,
      });
      badge.style.display = "inline-flex";
      badge.className = "status-tag " + (r.agent_won ? "st-ok" : "st-warn");
      badge.textContent = r.agent_won ? `胜出 +¥${r.improvement_yuan}` : "保持默认";
      const rows = (r.candidates || []).slice(0, 6).map((c) => (
        `<tr><td>${esc(c.source)}/${esc(c.stage)}</td><td class="r num">¥${Number(c.net_revenue_yuan).toFixed(1)}</td>`
        + `<td class="r num">${Number(c.max_temp_c).toFixed(1)}℃</td><td>${c.safe && c.feasible ? "通过" : "拒绝"}</td></tr>`
      )).join("");
      out.innerHTML = `<div style="margin-bottom:6px;">${esc(r.verdict || "")}（耗时 ${r.elapsed_s}s）</div>`
        + `<table class="dtable"><thead><tr><th>来源/阶段</th><th class="r">净收益</th><th class="r">最高温</th><th>校验</th></tr></thead><tbody>${rows}</tbody></table>`;
      if (r.agent_won && r.winner_params && Object.keys(r.winner_params).length && (State.boot.role || "admin") === "admin") {
        _winnerParams = r.winner_params;
        sApprove.style.display = "inline-flex";
      }
      toast("参数寻优试算完成", "ok");
    } catch (e) {
      out.textContent = "寻优失败：" + (e.message || "未知错误");
    } finally {
      sBtn.disabled = false;
    }
  });
  if (sApprove) sApprove.addEventListener("click", async () => {
    if (!_winnerParams) return;
    try {
      await API.post("/api/search/approve", { params: _winnerParams });
      toast("已采纳胜出参数，请重新求解", "ok");
      sApprove.style.display = "none";
    } catch (e) {
      toast("采纳失败：" + (e.message || "权限不足"), "err");
    }
  });

  const detail = $("#tr-detail", root);
  $$("tr[data-run]", root).forEach((tr) => tr.addEventListener("click", async () => {
    $$("tr[data-run]", root).forEach((x) => x.style.background = "");
    tr.style.background = "var(--accent-soft)";
    detail.innerHTML = `<div class="section-title">${ico("search")} 事件序列</div>
      <div class="empty-state"><div class="t">加载中…</div></div>`;
    detail.scrollIntoView({ behavior: "smooth", block: "nearest" });
    const id = tr.getAttribute("data-run") || "";
    let rt;
    try {
      rt = await API.get("/api/traces/" + encodeURIComponent(id));
    } catch (e) {
      detail.innerHTML = `<div class="section-title">${ico("search")} 事件序列</div>
        <div class="empty-state"><div class="ico">${ico("warn")}</div><div class="t">读取失败</div>
        <div class="d">${esc(e.message || "未知错误")}</div></div>`;
      return;
    }
    const spans = rt.spans || [];
    const maxDur = spans.reduce((a, s) => Math.max(a, Number(s.dur_ms) || 0), 0) || 1;
    detail.innerHTML = `
      <div class="section-title">${ico("search")} ${esc(TRACE_KIND[rt.kind] || rt.kind)}
        <span class="num" style="color:var(--text-3);font-weight:400;">${esc(rt.run_id)}</span></div>
      <div class="panel-card" style="font-size:12.5px;">
        ${_traceTag(rt.status)} <span class="num">整轮 ${_fmtMs(rt.duration_ms)}</span>
        <div style="margin-top:8px;">${_traceAttrs(rt.attrs) || '<span style="color:var(--text-3);">（本轮无附加属性）</span>'}</div>
      </div>
      <div class="table-wrap" style="margin-top:12px;"><table class="dtable">
        <thead><tr><th scope="col">环节</th><th style="text-align:center;">状态</th>
          <th class="r">耗时</th><th scope="col" style="width:34%;">占比</th>
          <th scope="col">属性</th></tr></thead>
        <tbody>${spans.length ? spans.map((s) => `
          <tr><td>${esc(s.name)}</td>
            <td style="text-align:center;">${_traceTag(s.status)}</td>
            <td class="r num" style="white-space:nowrap;">${_fmtMs(s.dur_ms)}</td>
            <td><div style="height:8px;border-radius:4px;background:var(--accent);
              width:${Math.max(2, Math.round((Number(s.dur_ms) || 0) / maxDur * 100))}%;"></div></td>
            <td style="font-size:11.5px;">${_traceAttrs(s.attrs)}</td></tr>`).join("")
          : `<tr><td colspan="5" style="color:var(--text-3);">本轮没有记录到环节</td></tr>`}
        </tbody></table></div>`;
  }));
}

function renderSizingAndBilling(root) {
  const months = Array.from(new Set((State.boot.dates || []).map((d) => String(d).slice(0, 7)))).sort();
  const defMonth = months[0] || "2024-07";
  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1 class="large-title">选型与对账</h1>
      </div>
    </div>

    <div class="section-title">${ico("money")} 规划期容量选型与 ROI 评估</div>
    <div class="panel-card" id="v31-sizing-card">
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:12.5px;">
        <label>功率网格(MW) <input id="v31-pmw" type="text" value="0.5,1.0,1.5,2.0" class="input" style="width:128px;margin-left:4px;"></label>
        <label>时长网格(h) <input id="v31-dur" type="text" value="1,2,3" class="input" style="width:92px;margin-left:4px;"></label>
        <label>光伏(kWp) <input id="v31-pv" type="number" min="0" max="20000" step="100" value="0" class="input" style="width:84px;margin-left:4px;"></label>
        <label>电池单价(元/kWh) <input id="v31-ckwh" type="number" min="100" step="50" value="800" class="input" style="width:82px;margin-left:4px;"></label>
        <label>贴现率(%) <input id="v31-dr" type="number" min="0" max="30" step="0.5" value="6" class="input" style="width:66px;margin-left:4px;"></label>
        <label>年限 <input id="v31-yrs" type="number" min="3" max="25" value="12" class="input" style="width:60px;margin-left:4px;"></label>
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" id="v31-dem"> 含需量节省</label>
        <button class="btn btn-sm" id="v31-sizing-run">${ico("play")} 并发运行容量选型</button>
      </div>
      <div id="v31-sizing-out" style="margin-top:12px;font-size:12.5px;color:var(--text-2);"></div>
      <div id="v31-sizing-chart" style="width:100%;height:240px;margin-top:10px;display:none;"></div>
      <div id="v31-sens-wrap" style="margin-top:10px;display:none;"></div>
    </div>

    <div class="section-title" style="margin-top:20px;">${ico("receipt")} 月度 Bid-to-Bill 结算对账单</div>
    <div class="panel-card" id="v31-bill-card">
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;font-size:12.5px;">
        <label>计费月份
          <select id="v31-month" class="input" style="width:116px;margin-left:4px;">
            ${months.map((m) => `<option value="${esc(m)}" ${m === defMonth ? "selected" : ""}>${esc(m)}</option>`).join("")}
          </select>
        </label>
        <label>基本电费口径
          <select id="v31-mode" class="input" style="width:auto;min-width:132px;margin-left:4px;">
            <option value="contract" selected>合同最大需量</option>
            <option value="actual">实际最大需量</option>
            <option value="capacity">变压器容量</option>
            <option value="none">单一制(无)</option>
          </select>
        </label>
        <label style="display:flex;align-items:center;gap:4px;cursor:pointer;"><input type="checkbox" id="v31-bill-md"> 需量联合优化</label>
        <button class="btn btn-sm" id="v31-bill-run">${ico("play")} 核算整月对账单</button>
        <button class="btn btn-sm" id="v31-bill-export">${ico("download")} 导出 Excel</button>
        <span id="v31-bill-badge" class="status-tag st-ok" style="display:none;"></span>
      </div>
      <div id="v31-bill-out" style="margin-top:12px;font-size:12.5px;color:var(--text-2);">
        按尖/峰/平/谷度电费率、1583 号基本电费、DR 净额与衰减计提生成严格闭合对账单（残差 &lt; 0.01 元）。
      </div>
    </div>
  `;

  const fmtY = (v) => {
    const n = Number(v || 0);
    return (n < 0 ? "-¥" : "¥") + Math.abs(n).toLocaleString("zh-CN", { maximumFractionDigits: 0 });
  };
  const parseGridStrict = (txt, label) => {
    const tokens = String(txt || "").split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean);
    if (!tokens.length) {
      return { error: `${label}请输入大于 0 的数值，用逗号分隔` };
    }
    const vals = [];
    for (const tok of tokens) {
      const num = Number(tok);
      if (!Number.isFinite(num) || num <= 0) {
        return { error: `${label}请输入大于 0 的数值，用逗号分隔` };
      }
      vals.push(num);
    }
    if (vals.length > 6) {
      return { error: `${label}项数超出限制，当前 ${vals.length} 项，限 1~6 项` };
    }
    return { values: vals };
  };

  const sBtn = $("#v31-sizing-run", root);
  sBtn.addEventListener("click", async () => {
    const out = $("#v31-sizing-out", root);
    const chartEl = $("#v31-sizing-chart", root);
    const sensWrap = $("#v31-sens-wrap", root);
    const pRes = parseGridStrict($("#v31-pmw", root).value, "功率网格");
    if (pRes.error) { out.textContent = pRes.error; toast(pRes.error, "err"); return; }
    const dRes = parseGridStrict($("#v31-dur", root).value, "时长网格");
    if (dRes.error) { out.textContent = dRes.error; toast(dRes.error, "err"); return; }
    sBtn.disabled = true;
    const bar = $("#solve-bar");
    if (bar) bar.style.width = "30%";
    out.textContent = "正在多线程并发评估容量网格…";
    try {
      const r = await API.post("/api/sizing/run", {
        power_mw_grid: pRes.values,
        duration_hours_grid: dRes.values,
        pv_kwp: Math.max(0, Number($("#v31-pv", root).value) || 0),
        capex_per_kwh: Number($("#v31-ckwh", root).value) || 800,
        discount_rate_pct: Number($("#v31-dr", root).value) || 6,
        project_years: Number($("#v31-yrs", root).value) || 12,
        include_demand_saving: $("#v31-dem", root).checked,
      });
      const b = r.best;
      const head = b
        ? `<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(135px,1fr));gap:8px;margin-bottom:10px;">`
          + `<div><span style="color:var(--text-3);">推荐容量</span><br><b class="num">${b.power_mw}MW / ${b.energy_mwh}MWh</b></div>`
          + `<div><span style="color:var(--text-3);">NPV</span><br><b class="num">${fmtY(b.npv_yuan)}</b></div>`
          + `<div><span style="color:var(--text-3);">IRR</span><br><b class="num">${b.irr_pct === null ? "无正根" : b.irr_pct.toFixed(2) + "%"}</b></div>`
          + `<div><span style="color:var(--text-3);">静态 / 动态回收期</span><br><b class="num">${b.static_payback_years ?? "—"} / ${b.dynamic_payback_years ?? "—"} 年</b></div>`
          + `<div><span style="color:var(--text-3);">有效寿命</span><br><b class="num">${b.effective_life_years.toFixed(1)} 年${b.warranty_capped ? "(保修封顶)" : ""}</b></div>`
          + `<div><span style="color:var(--text-3);">LCOS</span><br><b class="num">${b.lcos_yuan_per_kwh === null ? "—" : "¥" + b.lcos_yuan_per_kwh.toFixed(3) + "/kWh"}</b></div>`
          + `</div>`
        : "";
      const rows = (r.candidates || []).map((c, idx) => (
        `<tr style="${idx === 0 ? "background:var(--accent-soft);" : ""}">`
        + `<td class="num" style="white-space:nowrap;">${c.power_mw}MW / ${c.energy_mwh}MWh</td>`
        + `<td class="r num">${fmtY(c.capex_yuan)}</td>`
        + `<td class="r num">${fmtY(c.year1_net_cashflow_yuan)}</td>`
        + `<td class="r num">${c.annual_eq_cycles.toFixed(0)}</td>`
        + `<td class="r num">${fmtY(c.npv_yuan)}</td>`
        + `<td class="r num">${c.irr_pct === null ? "—" : c.irr_pct.toFixed(2) + "%"}</td>`
        + `<td class="r num">${c.static_payback_years ?? "—"}</td></tr>`
      )).join("");
      out.innerHTML = head
        + `<div style="font-size:11.5px;color:var(--text-3);margin-bottom:6px;">年化样本：${r.annualized_from_days} 天 → ${r.rep_days_used} 个典型日 · 耗时 ${r.elapsed_s}s</div>`
        + `<div class="table-wrap"><table class="dtable"><thead><tr><th>配置</th><th class="r">CAPEX</th><th class="r">首年净现金流</th><th class="r">年等效循环</th><th class="r">NPV</th><th class="r">IRR</th><th class="r">静态回收(年)</th></tr></thead><tbody>${rows}</tbody></table></div>`;
      if (b && Array.isArray(b.cashflows)) {
        chartEl.style.display = "block";
        const p = chartPalette();
        let cum = 0;
        const cumArr = b.cashflows.map((x) => { cum += Number(x); return Math.round(cum); });
        const yrs = b.cashflows.map((_, i) => `Y${i}`);
        mountChart(chartEl, {
          ...chartOption(),
          grid: { left: 16, right: 20, top: 32, bottom: 12, containLabel: true },
          legend: { top: 0, textStyle: { color: p.text, fontSize: 10 } },
          xAxis: axis({ type: "category", data: yrs }),
          yAxis: [
            axis({ type: "value", name: "年度现金流(元)", nameTextStyle: { color: p.title, fontSize: 9.5 } }),
            axis({ type: "value", name: "累计净现金流(元)", nameTextStyle: { color: p.title, fontSize: 9.5 }, splitLine: { show: false } }),
          ],
          series: [
            { name: "年度净现金流", type: "bar", data: b.cashflows.map((x) => Math.round(x)), itemStyle: { color: p.charge, opacity: 0.7 } },
            { name: "累计净现金流", type: "line", yAxisIndex: 1, data: cumArr, symbol: "circle", symbolSize: 4, itemStyle: { color: p.discharge }, lineStyle: { color: p.discharge, width: 2 } },
          ],
        });
      }
      const sm = r.sensitivity_matrix || {};
      if (sm.npv_grid && sm.npv_grid.length) {
        sensWrap.style.display = "block";
        const sRows = sm.npv_grid.map((row, ri) => (
          `<tr><td>CAPEX ×${sm.capex_scales[ri]}</td>`
          + row.map((v) => `<td class="r num" style="color:${v >= 0 ? "var(--accent)" : "var(--danger)"};">${fmtY(v)}</td>`).join("")
          + `</tr>`
        )).join("");
        sensWrap.innerHTML = `<div style="font-size:12px;font-weight:600;margin-bottom:4px;">3×3 敏感度矩阵（最优方案 NPV）</div>`
          + `<table class="dtable"><thead><tr><th>CAPEX / 收益</th>`
          + sm.spread_scales.map((ss) => `<th class="r">收益 ×${ss}</th>`).join("")
          + `</tr></thead><tbody>${sRows}</tbody></table>`;
      }
      toast("容量选型评估完成", "ok");
    } catch (e) {
      out.textContent = "选型失败：" + (e.message || "未知错误");
    } finally {
      sBtn.disabled = false;
      if (bar) { bar.style.width = "100%"; setTimeout(() => { bar.style.width = "0%"; }, 240); }
    }
  });

  const bBtn = $("#v31-bill-run", root);
  bBtn.addEventListener("click", async () => {
    const out = $("#v31-bill-out", root);
    const badge = $("#v31-bill-badge", root);
    bBtn.disabled = true;
    out.textContent = "正在并发核算整月对账单…";
    try {
      const r = await API.post("/api/billing/reconcile", {
        month: $("#v31-month", root).value,
        demand_mode: $("#v31-mode", root).value,
        optimize_demand: $("#v31-bill-md", root).checked,
      });
      const cb = r.cash_bill || null;
      const pe = r.project_economics || null;
      const cashBalanced = cb ? cb.cash_balanced : r.balanced;
      const cashErr = cb ? cb.cash_reconciliation_error_yuan : r.reconciliation_error_yuan;
      const cashSaving = cb?.cash_saving_yuan ?? r.bill_saving_yuan;
      const netEcon = pe?.net_economic_saving_yuan;
      const calAgingText = pe ? (pe.calendar_aging_included ? "是" : "否") : "否";
      const warnings = Array.isArray(r.incomplete_day_warnings) ? r.incomplete_day_warnings : [];
      const warnHtml = warnings.length
        ? `<div style="margin-bottom:10px;padding:8px 10px;border:1px solid #d97706;border-radius:8px;`
          + `background:rgba(217,119,6,0.12);color:var(--text-1);font-size:12px;">`
          + `<b>数据不完整告警：</b>${warnings.map((w) => esc(String(w))).join("；")}</div>`
        : "";
      badge.style.display = "inline-flex";
      badge.className = "status-tag " + (cashBalanced ? "st-ok" : "st-danger");
      badge.textContent = cashBalanced
        ? `现金账单守恒通过 · 残差 ¥${cashErr}`
        : `校验异常 · 残差 ¥${cashErr}`;
      out.innerHTML = warnHtml
        + `<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin-bottom:10px;">`
        + `<div><span style="color:var(--text-3);">无储能总账单</span><br><b class="num">${fmtY(r.no_storage_total_yuan)}</b></div>`
        + `<div><span style="color:var(--text-3);">含储能总成本</span><br><b class="num">${fmtY(r.with_storage_total_yuan)}</b></div>`
        + `<div><span style="color:var(--text-3);">现金账单节省（不含电池折旧）</span><br><b class="num" style="color:var(--accent);">${fmtY(cashSaving)}</b></div>`
        + `<div><span style="color:var(--text-3);">项目经济净收益（含电池折旧）</span><br><b class="num">${netEcon !== undefined ? fmtY(netEcon) : "—"}</b></div>`
        + `<div><span style="color:var(--text-3);">度电节省</span><br><b class="num">${fmtY(r.energy_saving_yuan)}</b></div>`
        + `<div><span style="color:var(--text-3);">基本电费节省</span><br><b class="num">${fmtY(r.basic_charge_saving_yuan)}</b></div>`
        + `<div><span style="color:var(--text-3);">月峰(前 → 后)</span><br><b class="num">${r.no_storage_peak_kw} → ${r.with_storage_peak_kw} kW</b></div>`
        + `</div>`
        + `<div style="font-size:12px;color:var(--text-3);">分时购电(kWh)：尖 ${r.period_energy_kwh["尖"]} / 峰 ${r.period_energy_kwh["峰"]} / 平 ${r.period_energy_kwh["平"]} / 谷 ${r.period_energy_kwh["谷"]} · 电池折旧计提 ${fmtY(r.degradation_cost_yuan)} · 含日历老化：${calAgingText} · 核算天数 ${r.days_count}</div>`;
      toast("月度对账单核算完成", "ok");
    } catch (e) {
      out.textContent = "对账失败：" + (e.message || "未知错误");
    } finally {
      bBtn.disabled = false;
    }
  });

  $("#v31-bill-export", root).addEventListener("click", async () => {
    const m = $("#v31-month", root).value;
    const dm = $("#v31-mode", root).value;
    const om = $("#v31-bill-md", root).checked ? "true" : "false";
    try {
      await API.download(`/api/export/bill?month=${encodeURIComponent(m)}&demand_mode=${encodeURIComponent(dm)}&optimize_demand=${om}`);
      toast("已导出月度对账单 Excel", "ok");
    } catch (e) {
      toast("导出失败：" + (e.message || "未知错误"), "err");
    }
  });
}

const RENDERERS = {
  dashboard: { render: renderDashboard, needsData: true },
  scheduling: { render: renderScheduling, needsData: true },
  forecast: { render: renderForecast, needsData: true },
  thermal: { render: renderThermal, needsData: true },
  dr: { render: renderDemandResponse, needsData: true },
  sizing: { render: renderSizingAndBilling, needsData: false },
  traces: { render: renderTraces, needsData: false },
  settings: { render: renderSettings, needsData: false },
};

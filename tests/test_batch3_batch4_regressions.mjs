/**
 * 批次 3 & 批次 4 最小回归验证脚本（TS-11 ~ TS-17 / TS-20 ~ TS-31 / OBS-2）
 * 直接解析并执行真实 web/css/app.css、web/index.html、web/js/api.js、web/js/app.js、web/js/pages.js、README.md、src/agents/llm_explainer.py。
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");

const cssSrc = fs.readFileSync(path.join(ROOT, "web/css/app.css"), "utf-8");
const htmlSrc = fs.readFileSync(path.join(ROOT, "web/index.html"), "utf-8");
const apiSrc = fs.readFileSync(path.join(ROOT, "web/js/api.js"), "utf-8");
const appSrc = fs.readFileSync(path.join(ROOT, "web/js/app.js"), "utf-8");
const pagesSrc = fs.readFileSync(path.join(ROOT, "web/js/pages.js"), "utf-8");
const readmeSrc = fs.readFileSync(path.join(ROOT, "README.md"), "utf-8");
const explainerSrc = fs.readFileSync(path.join(ROOT, "src/agents/llm_explainer.py"), "utf-8");

// ---------- WCAG 2.1 对比度计算 ----------
function hexToRgb(hex) {
  const h = hex.replace("#", "").trim();
  return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
}
function relLuminance([r, g, b]) {
  const f = (c) => {
    const s = c / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  };
  return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
}
function contrastRatio(rgb1, rgb2) {
  const l1 = relLuminance(rgb1);
  const l2 = relLuminance(rgb2);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}
function blendOver(fgRgba, bgRgb) {
  const [r, g, b, a] = fgRgba;
  return [
    Math.round(r * a + bgRgb[0] * (1 - a)),
    Math.round(g * a + bgRgb[1] * (1 - a)),
    Math.round(b * a + bgRgb[2] * (1 - a)),
  ];
}

// 1. TS-11：Toast pointer-events: none
{
  const toastsRule = cssSrc.match(/#toasts\s*\{[^}]+\}/)?.[0] || "";
  const toastRule = cssSrc.match(/\.toast\s*\{[^}]+\}/)?.[0] || "";
  assert(toastsRule.includes("pointer-events: none"), "TS-11: #toasts must have pointer-events: none");
  assert(toastRule.includes("pointer-events: none"), "TS-11: .toast must have pointer-events: none");
  console.log("PASS TS-11");
}

// 2. TS-12 & TS-13：API 中文错误提取、422 映射、断连包装与 uiConfirm 中文标题
async function testApiErrors() {
  const sb = {
    console, Error, Array, Object, String, RegExp, Promise,
    localStorage: { getItem: () => null, removeItem: () => {} },
    window: {},
    document: { createElement: () => ({}), body: { appendChild: () => {} } },
    esc: (s) => String(s ?? ""),
    fetch: async () => { throw new TypeError("Failed to fetch"); },
  };
  vm.createContext(sb);
  vm.runInContext(apiSrc + "\nthis.__API = API; this.__handleResp = _handleResp;", sb, { filename: "web/js/api.js" });

  // 400 with body.msg
  let err400;
  try {
    await sb.__handleResp({
      ok: false, status: 400, statusText: "Bad Request",
      json: async () => ({ ok: false, msg: "第 3 行时间戳早于或等于前一行" }),
    });
  } catch (e) { err400 = e; }
  assert(err400 && err400.message.includes("第 3 行") && !err400.message.includes("Bad Request"), "TS-12: 400 must use body.msg");

  // 409 overlap with body.msg
  let err409;
  try {
    await sb.__handleResp({
      ok: false, status: 409, statusText: "Conflict",
      json: async () => ({ ok: false, overlap: true, msg: "与已有DR事件时间重叠：14:00-16:00" }),
    });
  } catch (e) { err409 = e; }
  assert(err409 && err409.message.includes("时间重叠") && !err409.message.includes("Conflict"), "TS-12: 409 must use body.msg");

  // 422 Pydantic array
  let err422;
  try {
    await sb.__handleResp({
      ok: false, status: 422, statusText: "Unprocessable Entity",
      json: async () => ({
        detail: [
          { loc: ["body", "username"], msg: "String should have at least 1 character" },
          { loc: ["body", "password"], msg: "String should have at least 8 characters" },
        ],
      }),
    });
  } catch (e) { err422 = e; }
  assert(err422 && err422.message.includes("用户名至少需要 1 个字符") && err422.message.includes("口令至少需要 8 个字符"), "TS-13: 422 must translate to Chinese");
  assert(!/String should/i.test(err422.message), "TS-13: must not leak English pydantic text");

  // Network disconnect
  let errNet;
  try { await sb.__API.get("/api/bootstrap"); } catch (e) { errNet = e; }
  assert(errNet && errNet.message.includes("网络连接失败") && !errNet.message.includes("Failed to fetch"), "TS-13: network error must be Chinese");

  // uiConfirm default Chinese title
  assert(apiSrc.includes('function uiConfirm(msg, title = "操作确认")'), "TS-12: uiConfirm must have Chinese title");
  console.log("PASS TS-12 & TS-13");
}

// 3. TS-14, TS-15, TS-16, TS-21, TS-22, TS-23, TS-26, TS-27：路由 / 焦点 / 加载态 / 浮层 / 窄屏
{
  assert(appSrc.includes('a.skip-link[href="#content"]'), "TS-16: skip-link click interception required");
  assert(appSrc.includes('if (rawHash && !rawHash.startsWith("#/")) return;'), "TS-16: router must ignore pure anchor hash");
  assert(appSrc.includes('location.pathname + location.search + "#/dashboard"'), "TS-15: unknown hash must normalize to #/dashboard");
  assert(appSrc.includes("syncSubTabsFromRoute"), "TS-14: hashchange must sync subtabs on query change");
  assert(pagesSrc.includes("?tab=${encodeURIComponent(target.dataset.t)}"), "TS-14: bindSubTabs must sync ?tab= to URL");
  assert(appSrc.includes('sec.setAttribute("aria-busy", "true")') && appSrc.includes("正在加载页面数据…"), "TS-21: slow page load placeholder required");
  assert(appSrc.includes("closeTransientOverlays()"), "TS-26: route switch must close transient overlays");
  assert(appSrc.includes('window.matchMedia("(max-width: 900px)").matches') && appSrc.includes('$("#sidebar").classList.add("collapsed")'), "TS-27: narrow viewport nav click & ESC collapse required");
  assert(appSrc.includes('const target = $("#chat-input") || $("#btn-chat-close")'), "TS-22: chat open focus required");
  assert(htmlSrc.includes('id="welcome" role="dialog" aria-modal="true" aria-label="系统概览"'), "TS-23: #welcome must have dialog + aria-modal");
  assert(appSrc.includes('if (e.key !== "Tab" || w.style.display === "none") return;'), "TS-23: #welcome Tab focus trap required");
  console.log("PASS TS-14, TS-15, TS-16, TS-21, TS-22, TS-23, TS-26, TS-27");
}

// 4. TS-17, TS-20, TS-25, TS-29, TS-31, OBS-2
{
  assert(pagesSrc.includes("let refcInFlight = false;") && pagesSrc.includes("预测参数更新失败："), "TS-17: reforecast validation + lock + error toast required");
  assert(pagesSrc.includes('if (!confirmed) return;'), "TS-20: DR overlap cancel must not show error toast");
  assert(pagesSrc.includes('id="btn-mccfg" type="button" aria-expanded="false" aria-controls="fc-mccfg"'), "TS-25: #btn-mccfg aria-expanded/controls required");
  assert(pagesSrc.includes('box.classList.toggle("open", willShow)'), "TS-25: single click opens inner body");
  assert(pagesSrc.includes("请输入大于 0 的数值，用逗号分隔") && pagesSrc.includes("项数超出限制，当前"), "TS-29: sizing grid strict validation required");
  assert(readmeSrc.includes("8 个页面") && readmeSrc.includes("选型与对账"), "TS-31: README must list 8 pages including 选型与对账");
  assert(pagesSrc.includes("浅色 Arco Pro 风格，深色 BlockPulse 风格，切换即时生效，图表自动跟随"), "TS-31: appearance subtitle required");
  assert(explainerSrc.includes("45.0℃ 降额线") && explainerSrc.includes("55.0℃ 停机保护上限"), "OBS-2: explainer temp wording unified");
  assert(apiSrc.includes("低于 45℃ 降额线") && !apiSrc.includes("接近红线"), "OBS-2: KPI temp status aligned to 45℃ derating line");
  console.log("PASS TS-17, TS-20, TS-25, TS-29, TS-31, OBS-2");
}

// 5. TS-24：核对全站所有表单控件均具备可访问名称（aria-label 或 <label for>）
{
  const requiredControls = [
    "sp-socmin", "sp-socmax", "sp-power", "v32-up", "v32-dn",
    "xgb-depth", "xgb-lr", "xgb-n", "xgb-tc", "xgb-floor", "xgb-rec",
    "th-toggle", "th-scope",
    "dr-start", "dr-end", "dr-target", "dr-subsidy", "dr-type",
    "mp-sel", "mp-name", "mp-base", "mp-key", "mp-fmt", "lp-timeout",
    "mp-new-model", "lp-temp", "lp-tok", "lp-stream",
    "price-peak", "price-high", "price-flat", "price-valley",
    "pref-sys", "pref-anim", "pref-sb", "pref-compact",
    "u-name", "u-pwd", "u-role",
  ];
  for (const id of requiredControls) {
    const tagMatch = pagesSrc.match(new RegExp(`<(?:input|select)[^>]*id="${id}"[^>]*>`));
    assert(tagMatch, `TS-24: control #${id} not found in pages.js`);
    const hasAria = /aria-label="[^"]+"/.test(tagMatch[0]);
    const hasFor = new RegExp(`<label[^>]*for="${id}"`).test(pagesSrc);
    assert(hasAria || hasFor, `TS-24: control #${id} missing accessible name`);
  }
  assert(/data-model="\$\{esc\(m\)\}"\s+aria-label="启用模型/.test(pagesSrc), "TS-24: data-model checkbox missing aria-label");
  console.log(`PASS TS-24 (${requiredControls.length + 1} controls verified)`);
}

// 6. TS-28：WCAG AA (>= 4.5:1) 对比度实测
{
  const darkBlock = cssSrc.slice(0, cssSrc.indexOf('html[data-theme="light"]'));
  const lightBlock = cssSrc.slice(cssSrc.indexOf('html[data-theme="light"]'));
  const pick = (blk, name) => {
    const m = blk.match(new RegExp(`${name}:\\s*(#[0-9a-fA-F]{6})`));
    assert(m, `CSS token ${name} not found`);
    return m[1];
  };
  const lightAccent = pick(lightBlock, "--accent");
  const lightAccentText = pick(lightBlock, "--energy-accent");
  const darkAccent = pick(darkBlock, "--accent");

  const white = [255, 255, 255];
  const crLightBtn = contrastRatio(white, hexToRgb(lightAccent));
  const crDarkBtn = contrastRatio(white, hexToRgb(darkAccent));
  const lightNavBg = blendOver([0, 94, 196, 0.12], [236, 238, 244]);
  const crLightNav = contrastRatio(hexToRgb(lightAccentText), lightNavBg);
  const crLightMetric = contrastRatio(hexToRgb(lightAccent), white);

  assert(crLightBtn >= 4.5, `TS-28 light btn contrast ${crLightBtn.toFixed(2)} < 4.5`);
  assert(crDarkBtn >= 4.5, `TS-28 dark btn contrast ${crDarkBtn.toFixed(2)} < 4.5`);
  assert(crLightNav >= 4.5, `TS-28 light active nav contrast ${crLightNav.toFixed(2)} < 4.5`);
  assert(crLightMetric >= 4.5, `TS-28 light metric-value contrast ${crLightMetric.toFixed(2)} < 4.5`);

  console.log(
    `PASS TS-28 | light-btn(${lightAccent}): ${crLightBtn.toFixed(2)}:1 | dark-btn(${darkAccent}): ${crDarkBtn.toFixed(2)}:1 | light-nav(${lightAccentText}): ${crLightNav.toFixed(2)}:1 | light-metric(${lightAccent}): ${crLightMetric.toFixed(2)}:1`
  );
}

await testApiErrors();
console.log("ALL BATCH 3 & BATCH 4 REGRESSION TESTS PASSED");

/**
 * 批次 2 前端最小回归验证脚本（TS-01 ~ TS-08 / TS-10）
 * 零外部依赖：使用 Node 内置 vm + assert 直接加载真实 web/js/pages.js 与 web/js/app.js。
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, "..");

function makeElement(tag, attrs = {}) {
  const el = {
    tagName: tag.toUpperCase(),
    id: attrs.id || "",
    className: attrs.class || "",
    type: attrs.type || "",
    value: attrs.value !== undefined ? String(attrs.value) : "",
    checked: Boolean(attrs.checked),
    disabled: Boolean(attrs.disabled),
    dataset: {},
    style: {},
    textContent: "",
    isConnected: true,
    _html: "",
    _children: [],
    _listeners: {},
    _parent: null,
    setAttribute(k, v) {
      if (k === "id") this.id = String(v);
      else if (k === "class") this.className = String(v);
      else if (k.startsWith("data-")) {
        const key = k.slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase());
        this.dataset[key] = String(v);
      } else {
        this[k] = v;
      }
    },
    getAttribute(k) { return this[k]; },
    addEventListener(ev, fn) {
      (this._listeners[ev] = this._listeners[ev] || []).push(fn);
    },
    dispatchEvent(evObj) {
      const ev = typeof evObj === "string" ? { type: evObj } : evObj;
      ev.target = ev.target || this;
      ev.currentTarget = this;
      ev.preventDefault = ev.preventDefault || (() => {});
      let cur = this;
      while (cur) {
        const list = (cur._listeners[ev.type] || []).slice();
        for (const fn of list) fn({ ...ev, currentTarget: cur });
        cur = cur._parent;
      }
    },
    click() {
      if (this.disabled) return;
      this.dispatchEvent({ type: "click", target: this });
    },
    focus() {},
    showModal() { this.open = true; },
    close() { this.open = false; },
    remove() {
      this.isConnected = false;
      if (this._parent) {
        this._parent._children = this._parent._children.filter((c) => c !== this);
        this._parent = null;
      }
    },
    prepend(child) {
      child._parent = this;
      this._children.unshift(child);
    },
    appendChild(child) {
      child._parent = this;
      this._children.push(child);
      return child;
    },
    matches(sel) {
      if (sel.includes("input[type=checkbox]")) return this.tagName === "INPUT" && this.type === "checkbox";
      return false;
    },
    querySelector(sel) { return queryAll(sel, this)[0] || null; },
    querySelectorAll(sel) { return queryAll(sel, this); },
    checkValidity() { return true; },
    reportValidity() { return true; },
    classList: {
      add() {}, remove() {}, toggle() {}, contains() { return false; },
    },
  };
  Object.defineProperty(el, "innerHTML", {
    get() { return this._html; },
    set(html) {
      this._html = String(html);
      this._children = parseMinimalElements(this._html, this);
    },
  });
  return el;
}

function parseMinimalElements(html, parent) {
  const out = [];
  const tagRe = /<(input|select|button|div|span|option|table|tbody|tr|td|b)\b([^>]*)>/gi;
  let m;
  let lastSelect = null;
  let setBodyEl = null;
  while ((m = tagRe.exec(html)) !== null) {
    const tag = m[1].toLowerCase();
    const attrStr = m[2];
    const attrs = {};
    const attrRe = /([a-zA-Z0-9_-]+)(?:="([^"]*)")?/g;
    let am;
    while ((am = attrRe.exec(attrStr)) !== null) {
      const k = am[1];
      const v = am[2] !== undefined ? am[2] : true;
      attrs[k] = v;
    }
    const el = makeElement(tag, attrs);
    for (const [k, v] of Object.entries(attrs)) {
      if (k.startsWith("data-")) el.setAttribute(k, v);
      if (k === "disabled") el.disabled = true;
      if (k === "checked") el.checked = true;
      if (k === "selected") el.selected = true;
    }
    if ((el.className || "").split(/\s+/).includes("set-body")) {
      el._parent = parent;
      setBodyEl = el;
    } else {
      el._parent = setBodyEl || parent;
    }
    if (tag === "select") {
      el.options = [];
      lastSelect = el;
    } else if (tag === "option" && lastSelect) {
      lastSelect.options.push(el);
      if (el.selected || !lastSelect.value) lastSelect.value = el.value;
    }
    out.push(el);
  }
  return out;
}

function walk(node, acc = []) {
  for (const c of node._children || []) {
    acc.push(c);
    walk(c, acc);
  }
  return acc;
}

function queryAll(sel, root) {
  const all = walk(root);
  if (sel.startsWith("#")) {
    const parts = sel.split(/\s+/);
    const id = parts[0].slice(1);
    const found = all.filter((e) => e.id === id);
    if (parts.length === 1) return found;
    if (sel.includes("input[type=checkbox]")) {
      return all.filter((e) => e.tagName === "INPUT" && e.type === "checkbox" && e.dataset.model);
    }
    return found;
  }
  if (sel.startsWith(".")) {
    const cls = sel.slice(1);
    return all.filter((e) => (e.className || "").split(/\s+/).includes(cls));
  }
  return [];
}

function createSandbox() {
  const toasts = [];
  let confirmResult = false;
  let confirmCalls = 0;
  let reloadCount = 0;
  let serverProviders = {
    active_id: "p1",
    providers: [
      {
        id: "p1",
        name: "初始供应商",
        base_url: "https://api.deepseek.com/v1",
        api_format: "OpenAI 兼容 (/v1/chat/completions)",
        models: ["deepseek-chat"],
        enabled_models: ["deepseek-chat"],
        has_key: true,
        api_key_masked: "sk-****",
      },
    ],
    llm_params: { temperature: 0.3, max_tokens: 2048, timeout: 60, stream: false },
    presets: [],
  };
  let failTest = false;
  let failSave = false;
  let saveCalls = [];
  let loginCalls = 0;
  let loginDelayMs = 40;
  let isCustomBoot = false;

  const body = makeElement("body");
  const demoBanner = makeElement("div", { id: "demo-banner" });
  demoBanner.style.display = "flex";
  const uploadResult = makeElement("div", { id: "upload-result" });
  const uploadLoaded = makeElement("div", { id: "upload-loaded" });
  const uploadDlg = makeElement("dialog", { id: "upload-dlg" });
  body.appendChild(demoBanner);
  body.appendChild(uploadResult);
  body.appendChild(uploadLoaded);
  body.appendChild(uploadDlg);

  const $ = (sel, root = body) => queryAll(sel, root)[0] || null;
  const $$ = (sel, root = body) => queryAll(sel, root);

  const storage = new Map();
  const sandbox = {
    console,
    Math,
    Number,
    String,
    Boolean,
    Array,
    Object,
    Set,
    Map,
    Promise,
    JSON,
    Date,
    RegExp,
    URLSearchParams,
    setTimeout,
    clearTimeout,
    requestAnimationFrame: (fn) => fn(),
    AUTH_TOKEN_KEY: "tideshift_token",
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => storage.set(k, String(v)),
      removeItem: (k) => storage.delete(k),
    },
    sessionStorage: {
      getItem: () => null,
      setItem: () => {},
    },
    location: {
      hash: "#/settings",
      reload: () => { reloadCount += 1; },
    },
    document: {
      body,
      documentElement: { classList: { toggle() {} }, setAttribute() {} },
      createElement: (tag) => makeElement(tag),
      getElementById: (id) => $("#" + id, body),
      querySelector: (sel) => $(sel, body),
      addEventListener() {},
    },
    window: {
      matchMedia: () => ({ matches: false }),
      addEventListener() {},
    },
    $,
    $$,
    esc: (s) => String(s ?? ""),
    ico: (n) => `[${n}]`,
    iconize: (s) => String(s ?? ""),
    toast: (msg, level = "info") => { toasts.push({ msg, level }); },
    uiConfirm: async (msg) => { confirmCalls += 1; return confirmResult; },
    uiPrompt: async () => null,
    engineCfg: () => ({ price_periods: [] }),
    thermalVal: () => "—",
    collectSettingsParams: async () => {},
    State: {
      boot: {
        role: "admin",
        username: "admin",
        params: { price_peak: 1.2, price_high: 1.0, price_flat: 0.6, price_valley: 0.3, orchestrator: "LangGraph" },
        data_info: { is_custom: false, rows: 96, days: 1 },
      },
      theme: "light",
      pages: {},
      page: "settings",
      mpEditId: null,
    },
    API: {
      async get(url) {
        if (url === "/api/providers") return JSON.parse(JSON.stringify(serverProviders));
        if (url === "/api/auth/users") return { users: [{ username: "admin", role: "admin" }] };
        if (url === "/api/bootstrap") {
          return {
            ...sandbox.State.boot,
            data_info: { is_custom: isCustomBoot, rows: isCustomBoot ? 96 : 672, days: isCustomBoot ? 1 : 7 },
          };
        }
        return {};
      },
      async post(url, bodyObj) {
        if (url === "/api/providers/test") {
          if (failTest) { const err = new Error("Internal Server Error"); err.status = 500; throw err; }
          return { ok: true, msg: "连接成功" };
        }
        if (url === "/api/providers/save") {
          if (failSave) { const err = new Error("Internal Server Error"); err.status = 500; throw err; }
          saveCalls.push(JSON.parse(JSON.stringify(bodyObj.state)));
          serverProviders = JSON.parse(JSON.stringify(bodyObj.state));
          return { ok: true };
        }
        if (url === "/api/settings/save") return { ok: true, msg: "已保存" };
        return { ok: true };
      },
      async upload() {
        isCustomBoot = true;
        return { ok: true, msg: "已加载 96 条数据" };
      },
    },
    fetch: async (url) => {
      if (url === "/api/auth/login") {
        loginCalls += 1;
        await new Promise((r) => setTimeout(r, loginDelayMs));
        return { ok: true, json: async () => ({ token: "jwt-ok", must_change: false }) };
      }
      return { ok: true, json: async () => ({}) };
    },
    App: {
      refreshAgentCard() {},
      renderDataCaption() {},
      runSolve() {},
      renderPage(id) {
        if (id === "settings" && sandbox._settingsRoot) {
          return sandbox._renderSettings(sandbox._settingsRoot);
        }
      },
    },
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;

  const pagesSrc = fs.readFileSync(path.join(ROOT, "web/js/pages.js"), "utf-8");
  const appSrc = fs.readFileSync(path.join(ROOT, "web/js/app.js"), "utf-8");
  vm.createContext(sandbox);
  vm.runInContext(pagesSrc, sandbox, { filename: "web/js/pages.js" });

  // 提取 window.__showLogin 与 App.syncDemoBanner / App.doUpload / App.refreshUploadDlg
  const loginStart = appSrc.indexOf("window.__showLogin = function");
  const loginEnd = appSrc.indexOf("/* must_change 期间的改密引导");
  assert(loginStart > 0 && loginEnd > loginStart, "failed to locate __showLogin in app.js");
  vm.runInContext(appSrc.slice(loginStart, loginEnd), sandbox, { filename: "web/js/app.js#login" });

  const syncMatch = appSrc.match(/syncDemoBanner\(\)\s*\{[\s\S]*?\n  \},/);
  const uploadMatch = appSrc.match(/async doUpload\(file\)\s*\{[\s\S]*?\n  \},/);
  const refreshMatch = appSrc.match(/refreshUploadDlg\(\)\s*\{[\s\S]*?\n  \},/);
  assert(syncMatch && uploadMatch && refreshMatch, "failed to locate upload/banner methods in app.js");
  vm.runInContext(`Object.assign(App, { ${syncMatch[0]} ${uploadMatch[0]} ${refreshMatch[0]} });`, sandbox);

  return {
    sandbox,
    body,
    toasts,
    getServerProviders: () => serverProviders,
    getSaveCalls: () => saveCalls,
    setFailTest: (v) => { failTest = v; },
    setFailSave: (v) => { failSave = v; },
    setConfirmResult: (v) => { confirmResult = v; },
    getConfirmCalls: () => confirmCalls,
    getLoginCalls: () => loginCalls,
    getReloadCount: () => reloadCount,
    demoBanner,
  };
}

async function run() {
  const ctx = createSandbox();
  const { sandbox, body, toasts } = ctx;
  const root = makeElement("section", { id: "page-settings" });
  body.appendChild(root);
  sandbox._settingsRoot = root;

  // --- TS-01 & TS-02 ---
  await sandbox._renderSettings(root);
  const selBefore = sandbox.$("#mp-sel", root).options.length;
  assert.equal(selBefore, 1);

  sandbox.$("#mp-add", root).click();
  const selAfterAdd = sandbox.$("#mp-sel", root);
  assert.equal(selAfterAdd.options.length, 2, "TS-01: #mp-sel option count should increase by 1");
  assert.equal(sandbox.$("#settings-dirty-bar", root).style.display, "flex", "TS-01: dirty bar should be visible");

  const newModelInput = sandbox.$("#mp-new-model", root);
  newModelInput.value = "glm-4.7-test";
  sandbox.$("#mp-add-model", root).click();
  const modelBoxes = sandbox.$$("#mp-models input[type=checkbox]", root);
  assert(modelBoxes.some((c) => c.dataset.model === "glm-4.7-test" && c.checked), "TS-02: new model should appear and be checked");
  assert.equal(sandbox.$("#mp-new-model", root).value, "", "TS-02: input should be cleared");

  sandbox.$("#mp-save", root).click();
  await new Promise((r) => setTimeout(r, 20));
  await sandbox._renderSettings(root);
  assert.equal(ctx.getServerProviders().providers.length, 2, "TS-01: saved provider should persist");
  assert(
    ctx.getServerProviders().providers[1].models.includes("glm-4.7-test"),
    "TS-02: saved model should persist after reload"
  );
  console.log("PASS TS-01 & TS-02");

  // --- TS-03 ---
  const tempEl = sandbox.$("#lp-temp", root);
  tempEl.value = "0.75";
  tempEl.dispatchEvent({ type: "input", target: tempEl });
  assert.equal(sandbox.$("#settings-dirty-bar", root).style.display, "flex", "TS-03: dirty bar should show on #lp-temp change");
  sandbox.$("#st-dirty-save", root).click();
  await new Promise((r) => setTimeout(r, 20));
  const afterProviders = await sandbox.API.get("/api/providers");
  assert.equal(afterProviders.llm_params.temperature, 0.75, "TS-03: temperature should be persisted via dirty bar save");
  assert.equal(sandbox.$("#settings-dirty-bar", root).style.display, "none", "TS-03: dirty bar should hide after save");
  console.log("PASS TS-03");

  // --- TS-04 & TS-05 ---
  ctx.setFailTest(true);
  const testBtn = sandbox.$("#mp-test", root);
  testBtn.click();
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(testBtn.disabled, false, "TS-04: #mp-test must re-enable after 500");
  assert(toasts.some((t) => t.level === "err" && t.msg.includes("连接测试失败")), "TS-04: error toast required");
  ctx.setFailTest(false);

  ctx.setFailSave(true);
  const streamEl = sandbox.$("#lp-stream", root);
  assert.equal(streamEl.checked, false);
  streamEl.checked = true;
  streamEl.dispatchEvent({ type: "change", target: streamEl });
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(streamEl.checked, false, "TS-05: #lp-stream DOM must roll back on 500");
  assert(toasts.some((t) => t.level === "err" && t.msg.includes("保存失败")), "TS-05: error toast must use 'err' level");

  ctx.setFailSave(false);
  sandbox.$("#mp-save", root).click();
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(ctx.getServerProviders().llm_params.stream, false, "TS-05: memory stream must stay false (not polluted)");
  console.log("PASS TS-04 & TS-05");

  // --- TS-06 ---
  const savesBeforeDel = ctx.getSaveCalls().length;
  ctx.setConfirmResult(false);
  sandbox.$("#mp-del", root).click();
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(ctx.getConfirmCalls(), 1, "TS-06: uiConfirm must be shown before delete");
  assert.equal(ctx.getSaveCalls().length, savesBeforeDel, "TS-06: cancel must not send save request");

  // 确认删除第 2 个供应商后仅剩 1 个，按钮必须禁用
  ctx.setConfirmResult(true);
  sandbox.$("#mp-del", root).click();
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(ctx.getServerProviders().providers.length, 1);
  assert.equal(sandbox.$("#mp-del", root).disabled, true, "TS-06: delete must be disabled when only 1 provider remains");
  console.log("PASS TS-06");

  // --- TS-07 & TS-08 ---
  sandbox.__showLogin();
  const dlg = sandbox.$("#login-veil", body);
  sandbox.$("#login-user", body).value = "admin";
  sandbox.$("#login-pass", body).value = "test-password-123";
  dlg.dispatchEvent({ type: "keydown", key: "Enter", repeat: false });
  dlg.dispatchEvent({ type: "keydown", key: "Enter", repeat: false });
  dlg.dispatchEvent({ type: "keydown", key: "Enter", repeat: true });
  await new Promise((r) => setTimeout(r, 90));
  assert.equal(ctx.getLoginCalls(), 1, "TS-08: 3 rapid Enter presses must emit only 1 login request");
  assert.equal(ctx.getReloadCount(), 1, "TS-07: login should succeed and trigger reload without TypeError");
  console.log("PASS TS-07 & TS-08");

  // --- TS-10 ---
  assert.equal(ctx.demoBanner.style.display, "flex");
  await sandbox.App.doUpload({ name: "custom.csv" });
  assert.equal(ctx.demoBanner.style.display, "none", "TS-10: #demo-banner must hide immediately after custom CSV upload");
  console.log("PASS TS-10");

  console.log("ALL BATCH 2 FRONTEND REGRESSION TESTS PASSED");
}

run().catch((err) => {
  console.error(err);
  process.exit(1);
});

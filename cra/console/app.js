"use strict";

(() => {
  const root = document.getElementById("root");
  const PAGES = [
    ["overview", "总览"],
    ["accounts", "账号"],
    ["keys", "调用密钥"],
    ["proxies", "代理"],
    ["calls", "调用记录"],
    ["usage", "用量"],
  ];
  const ENDPOINTS = { "chat.completions": "OpenAI 对话", "responses": "Responses", "files.upload": "上传文件", "api.chat": "原生对话（已删）", "api.files.upload": "上传文件（旧）" };
  const state = { version: "", accounts: [], keys: [], proxies: [], logged: false };

  // ---------- 小工具 ----------

  function h(tag, attrs, ...children) {
    const el = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") el.className = value;
      else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
      else if (key === "value") el.value = value;
      else if (value === true) el.setAttribute(key, "");
      else el.setAttribute(key, String(value));
    }
    for (const child of children.flat(Infinity)) {
      if (child === null || child === undefined || child === false) continue;
      el.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return el;
  }

  function svg(tag, attrs, ...children) {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs || {})) el.setAttribute(key, String(value));
    for (const child of children.flat()) {
      if (child === null || child === undefined) continue;
      el.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return el;
  }

  async function api(method, path, body) {
    const opts = { method, credentials: "same-origin", headers: { "X-CRA-Admin": "1" } };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch("/admin/api" + path, opts);
    let data = null;
    try { data = await res.json(); } catch (_) { data = null; }
    if (!res.ok) {
      const err = new Error((data && data.error && data.error.message) || ("请求失败（HTTP " + res.status + "）"));
      err.status = res.status;
      err.code = data && data.error && data.error.code;
      if (res.status === 401 && err.code === "login_required" && state.logged) {
        // 登录过期了：回登录页（没登录时的 401 是正常的，不在这里处理）
        state.logged = false;
        render();
      }
      throw err;
    }
    return data;
  }

  const now = () => Math.floor(Date.now() / 1000);

  function ago(ts) {
    if (!ts) return "—";
    const d = now() - ts;
    if (d < 0) return later(ts);
    if (d < 60) return "刚刚";
    if (d < 3600) return Math.floor(d / 60) + " 分钟前";
    if (d < 86400) return Math.floor(d / 3600) + " 小时前";
    if (d < 86400 * 30) return Math.floor(d / 86400) + " 天前";
    return dateText(ts);
  }

  function later(ts) {
    const d = ts - now();
    if (d <= 0) return "已到";
    if (d < 3600) return Math.ceil(d / 60) + " 分钟后";
    if (d < 86400) return Math.ceil(d / 3600) + " 小时后";
    return Math.ceil(d / 86400) + " 天后";
  }

  function dateText(ts, withTime) {
    if (!ts) return "—";
    const d = new Date(ts * 1000);
    const pad = (n) => String(n).padStart(2, "0");
    const day = d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
    return withTime ? day + " " + pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds()) : day;
  }

  function ms(value) {
    if (!value) return "—";
    return value < 1000 ? value + " ms" : (value / 1000).toFixed(value < 10000 ? 1 : 0) + " s";
  }

  function num(value) {
    return Number(value || 0).toLocaleString("zh-CN");
  }

  function badge(kind, text) {
    return h("span", { class: "badge " + kind }, text);
  }

  async function copy(text, button) {
    try {
      await navigator.clipboard.writeText(text);
      if (button) { const old = button.textContent; button.textContent = "已复制"; setTimeout(() => (button.textContent = old), 1400); }
    } catch (_) {
      window.prompt("复制下面的内容：", text);
    }
  }

  function dialog({ title, desc, body, ok = "确定", danger = false, cancel = "取消", onOk, wide = false }) {
    return new Promise((resolve) => {
      const error = h("p", { class: "error-text hidden" });
      const okBtn = h("button", { class: "btn " + (danger ? "danger" : "primary"), type: "submit" }, ok);
      const form = h("form", { method: "dialog" },
        h("div", { class: "dialog-head" }, h("h3", {}, title), desc ? h("p", {}, desc) : null),
        h("div", { class: "dialog-body" }, error, body || null),
        h("div", { class: "dialog-foot" },
          cancel ? h("button", { class: "btn", type: "button", onclick: () => close(false) }, cancel) : null,
          ok ? okBtn : null));
      const box = h("dialog", {}, form);
      if (wide) box.style.width = "min(680px, calc(100vw - 32px))";
      document.body.append(box);
      let done = false;
      function close(result) {
        if (done) return;
        done = true;
        box.close();
        box.remove();
        resolve(result);
      }
      box.addEventListener("cancel", (e) => { e.preventDefault(); close(false); });
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!onOk) return close(true);
        okBtn.disabled = true;
        error.classList.add("hidden");
        try {
          const result = await onOk();
          if (result !== false) close(result === undefined ? true : result);
        } catch (err) {
          error.textContent = err.message;
          error.classList.remove("hidden");
        } finally {
          okBtn.disabled = false;
        }
      });
      box.showModal();
      const first = body && body.querySelector && body.querySelector("input[type=text], input[type=password], textarea");
      if (first) first.focus();
    });
  }

  function confirmBox(title, desc, ok = "删除") {
    return dialog({ title, desc, ok, danger: true });
  }

  function alertBox(title, desc) {
    return dialog({ title, desc, ok: "好的", cancel: null });
  }

  function field(label, input, hint) {
    return h("label", { class: "field" }, h("span", {}, label), input, hint ? h("div", { class: "hint" }, hint) : null);
  }

  function proxyLabel(ref) {
    if (!ref) return "默认出口";
    if (ref === "direct") return "直连";
    if (ref.startsWith("id:")) {
      const p = state.proxies.find((x) => x.id === ref.slice(3));
      return p ? p.name : "（已删除的代理）";
    }
    return ref;
  }

  // 代理选择：默认 / 直连 / 代理表里的 / 自定义地址
  function proxyPicker(value, { defaultText = "默认出口" } = {}) {
    const select = h("select", {},
      h("option", { value: "" }, defaultText),
      h("option", { value: "direct" }, "直连（不走代理）"),
      state.proxies.map((p) => h("option", { value: "id:" + p.id }, p.name + "（" + p.url + "）")),
      h("option", { value: "custom" }, "自定义地址…"));
    const custom = h("input", { type: "text", placeholder: "http://主机:端口 或 socks5://用户:密码@主机:端口", class: "hidden" });
    const known = !value || value === "direct" || value.startsWith("id:");
    select.value = known ? value : "custom";
    if (!known) { custom.classList.remove("hidden"); custom.placeholder = "留空则保持原来的地址（" + value + "）"; }
    select.addEventListener("change", () => custom.classList.toggle("hidden", select.value !== "custom"));
    const wrap = h("div", { class: "inline" }, select, custom);
    wrap.getValue = () => {
      if (select.value !== "custom") return select.value;
      const typed = custom.value.trim();
      return typed || (known ? "" : null);
    };
    return wrap;
  }

  async function loadProxies() {
    const data = await api("GET", "/proxies");
    state.proxies = data.proxies;
    return data;
  }

  // ---------- 外壳 ----------

  function currentPage() {
    const name = location.hash.replace(/^#\/?/, "");
    return PAGES.some(([key]) => key === name) ? name : "overview";
  }

  // 左栏图标：24 格，1.6 的线（选中时加粗），圆头圆角
  const ICONS = {
    logo: ["M5 4.75h14A2.25 2.25 0 0 1 21.25 7v8.5A2.25 2.25 0 0 1 19 17.75h-7.5L7 21.25v-3.5H5A2.25 2.25 0 0 1 2.75 15.5V7A2.25 2.25 0 0 1 5 4.75z", "M9 9.5 7 11.25 9 13M15 9.5l2 1.75L15 13"],
    overview: ["M4 6.25A2.25 2.25 0 0 1 6.25 4h2.5A2.25 2.25 0 0 1 11 6.25v2.5A2.25 2.25 0 0 1 8.75 11h-2.5A2.25 2.25 0 0 1 4 8.75z", "M13 6.25A2.25 2.25 0 0 1 15.25 4h2.5A2.25 2.25 0 0 1 20 6.25v2.5A2.25 2.25 0 0 1 17.75 11h-2.5A2.25 2.25 0 0 1 13 8.75z", "M4 15.25A2.25 2.25 0 0 1 6.25 13h2.5A2.25 2.25 0 0 1 11 15.25v2.5A2.25 2.25 0 0 1 8.75 20h-2.5A2.25 2.25 0 0 1 4 17.75z", "M13 15.25A2.25 2.25 0 0 1 15.25 13h2.5A2.25 2.25 0 0 1 20 15.25v2.5A2.25 2.25 0 0 1 17.75 20h-2.5A2.25 2.25 0 0 1 13 17.75z"],
    accounts: ["M9 4.5a3.5 3.5 0 1 1 0 7 3.5 3.5 0 0 1 0-7z", "M3.25 19.75c.75-3.3 3-5.25 5.75-5.25s5 1.95 5.75 5.25", "M15.5 4.9a3.5 3.5 0 0 1 0 6.2", "M17.25 14.8c1.75.75 2.9 2.45 3.25 4.95"],
    keys: ["M8 11a4.5 4.5 0 1 1 0 9 4.5 4.5 0 0 1 0-9z", "M11.2 12.3 19.5 4", "M16.25 7.25l2.5 2.5", "M13.75 9.75l2 2"],
    proxies: ["M12 3.5a8.5 8.5 0 1 1 0 17 8.5 8.5 0 0 1 0-17z", "M3.75 12h16.5", "M12 3.5c2.25 2.35 3.4 5.2 3.4 8.5s-1.15 6.15-3.4 8.5c-2.25-2.35-3.4-5.2-3.4-8.5s1.15-6.15 3.4-8.5z"],
    calls: ["M9 6.5h11", "M9 12h11", "M9 17.5h11", "M4.25 6.5h.5", "M4.25 12h.5", "M4.25 17.5h.5"],
    usage: ["M5.5 20v-7", "M12 20V4", "M18.5 20V10"],
    logout: ["M13.5 4.25h3.75a2.5 2.5 0 0 1 2.5 2.5v10.5a2.5 2.5 0 0 1-2.5 2.5H13.5", "M9.5 8 5.5 12l4 4", "M5.75 12H15"],
  };

  function icon(name) {
    return svg("svg", { class: "icon", viewBox: "0 0 24 24", "aria-hidden": "true" }, (ICONS[name] || []).map((d) => svg("path", { d })));
  }

  function railItem(tag, attrs, name, label) {
    return h(tag, { ...attrs, class: "rail-item " + (attrs.class || "") }, icon(name), h("span", { class: "label" }, label));
  }

  async function render() {
    root.textContent = "";
    if (!state.logged) {
      try {
        const info = await api("GET", "/session");
        state.version = info.version;
        state.logged = true;
      } catch (_) {
        root.append(loginView());
        return;
      }
    }
    const page = currentPage();
    const title = (PAGES.find(([key]) => key === page) || [])[1] || "";
    document.title = title + " · chatgpt-reverse-api";
    const main = h("main", { class: "sheet" });
    root.append(h("div", { class: "shell" },
      h("nav", { class: "rail" },
        h("div", { class: "rail-brand" }, icon("logo"),
          h("div", { class: "brand-text" }, h("div", { class: "brand-name" }, "chatgpt-reverse-api"), h("div", { class: "brand-ver" }, "v" + state.version))),
        PAGES.map(([key, label]) => railItem("a", { href: "#/" + key, class: key === page ? "on" : "", "aria-current": key === page ? "page" : null }, key, label)),
        h("div", { class: "rail-foot" }, railItem("button", { type: "button", onclick: logout }, "logout", "退出登录"))),
      main));
    try {
      await VIEWS[page](main);
    } catch (err) {
      main.append(h("div", { class: "empty" }, "加载失败：" + err.message));
    }
  }

  function loginView() {
    const input = h("input", { type: "password", autocomplete: "current-password", placeholder: "管理密钥" });
    const error = h("p", { class: "error-text hidden" });
    const button = h("button", { class: "btn primary block", type: "submit" }, "登录");
    const form = h("form", {}, input, error, button,
      h("p", { class: "hint center" }, "管理密钥是启动时设置的 CRA_ADMIN_KEY；没设置的话在数据目录的 admin_key.txt 里"));
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      button.disabled = true;
      error.classList.add("hidden");
      try {
        await api("POST", "/login", { key: input.value });
        state.logged = false;
        await render();
      } catch (err) {
        error.textContent = err.message;
        error.classList.remove("hidden");
      } finally {
        button.disabled = false;
      }
    });
    setTimeout(() => input.focus(), 0);
    document.title = "登录 · chatgpt-reverse-api";
    return h("div", { class: "login" }, h("div", { class: "login-box" },
      h("div", { class: "login-mark" }, icon("logo")), h("h1", {}, "chatgpt-reverse-api"),
      h("p", { class: "muted" }, "登录管理后台"), form));
  }

  async function logout() {
    try { await api("POST", "/logout"); } catch (_) { /* 忽略 */ }
    state.logged = false;
    render();
  }

  // 每页顶上一行：标题 + 右边的按钮（停在顶上）；下面一行灰色小字说明
  function head(title, desc, ...actions) {
    const frag = document.createDocumentFragment();
    frag.append(h("div", { class: "page-head" }, h("h1", {}, title),
      actions.length ? h("div", { class: "actions" }, actions) : null));
    if (desc) frag.append(h("p", { class: "page-desc" }, desc));
    return frag;
  }

  // ---------- 总览 ----------

  function dailyChart(daily, days, tzOffset) {
    const offsetDay = Math.floor((Date.now() / 1000 + (tzOffset || 0) * 60) / 86400);
    const byDay = new Map(daily.map((d) => [d.day, d]));
    const cols = [];
    for (let i = days - 1; i >= 0; i--) {
      const day = offsetDay - i;
      const d = byDay.get(day) || {};
      cols.push({ day, ok: d.ok || 0, bad: (d.calls || 0) - (d.ok || 0) });
    }
    const max = Math.max(1, ...cols.map((c) => c.ok + c.bad));
    const total = cols.reduce((a, c) => a + c.ok + c.bad, 0);
    const chart = h("div", { class: "chart", role: "img", "aria-label": "最近 " + days + " 天共调用 " + total + " 次" },
      h("div", { class: "chart-line top" }), h("div", { class: "chart-line mid" }), h("div", { class: "chart-line base" }));
    // 日期写几个：电脑上最多 16 个，手机上 6 个左右，免得挤在一起
    const narrow = window.innerWidth <= 760;
    const every = cols.length <= (narrow ? 7 : 16) ? 1 : Math.ceil(cols.length / (narrow ? 6 : 12));
    cols.forEach((c, i) => {
      const sum = c.ok + c.bad;
      const stack = h("div", { class: "stack" });
      if (sum) {
        const bar = h("div", { class: "bar" });
        bar.style.height = (sum / max) * 100 + "%";
        if (c.bad) { const bad = h("i", { class: "bad" }); bad.style.height = (c.bad / sum) * 100 + "%"; bar.append(bad); }
        if (c.ok) bar.append(h("i", { class: "ok" }));
        stack.append(bar);
      }
      chart.append(h("div", { class: "col", title: dayLabel(c.day) + "：成功 " + c.ok + "，失败 " + c.bad },
        stack, h("span", { class: "axis" }, i % every === 0 ? dayLabel(c.day) : "")));
    });
    return chart;
  }

  function dayLabel(day) {
    const d = new Date(day * 86400 * 1000);
    return (d.getUTCMonth() + 1) + "/" + d.getUTCDate();
  }

  function callsTable(rows, compact) {
    if (!rows.length) return h("div", { class: "empty" }, compact ? "没有失败的调用" : "没有调用记录");
    const keyName = (id) => (id === "env" ? "环境变量密钥" : (state.keys.find((k) => k.id === id) || {}).name || id || "—");
    const accountName = (id) => { const a = state.accounts.find((x) => x.id === id); return a ? (a.label || a.email || id) : (id || "—"); };
    return h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "时间"), h("th", {}, "接口"), compact ? null : h("th", {}, "模型"),
        h("th", {}, "密钥"), h("th", {}, "账号"), h("th", {}, "结果"), h("th", { class: "right" }, "首字"),
        h("th", { class: "right" }, "总用时"), compact ? null : h("th", { class: "right" }, "输出字数"))),
      h("tbody", {}, rows.map((r) => h("tr", {},
        h("td", { class: "num" }, dateText(r.at, true)),
        h("td", {}, ENDPOINTS[r.endpoint] || r.endpoint, r.stream ? h("span", { class: "sub" }, "流式") : null),
        compact ? null : h("td", { class: "mono" }, r.model || "—"),
        h("td", {}, keyName(r.key_id)),
        h("td", {}, accountName(r.account_id)),
        h("td", {}, r.ok ? badge("ok", "成功") : badge("bad", r.error_code || "失败"),
          r.ok ? null : h("span", { class: "sub" }, "HTTP " + r.http_status)),
        h("td", { class: "right num" }, ms(r.first_ms)),
        h("td", { class: "right num" }, ms(r.duration_ms)),
        compact ? null : h("td", { class: "right num" }, num(r.out_chars)))))));
  }

  // 默认模型：和网页版的模型选择器一样。选了“默认”时上面一行是“模型名 档位 ›”；选了别的模型时是档位（蓝字）和
  // 模型名 ›，右上角“重置为默认”（回到默认 · 6.2 即时）；这一档能选“快速”时左上角是闪电。点模型名弹出“选择模型”：
  // 默认、每个系列最新的模型、旧版模型（子菜单，将下线的写日期）
  // 网页版那样的模型选择器。choice 是（模型、档位[、fast]），没有就停在第一项；path 是读哪份目录（总的，或者某个账号自己的）；
  // 选的变了、读不出来时调 notify(能不能保存, 要显示的话)。
  function modelPicker(choice, path, notify) {
    const stroke = { fill: "none", stroke: "currentColor", "stroke-width": 1.7, "stroke-linecap": "round", "stroke-linejoin": "round" };
    const value = h("strong", { "aria-live": "polite" }, "正在读取模型");
    const caption = h("button", { type: "button", class: "picker-model", "aria-haspopup": "menu", "aria-expanded": "false", disabled: true });
    const reset = h("button", { type: "button", class: "picker-icon", title: "重置为默认", "aria-label": "重置为默认", hidden: true },
      svg("svg", { width: 16, height: 16, viewBox: "0 0 24 24", ...stroke }, svg("path", { d: "M3 12a9 9 0 1 0 3-6.7L3 8" }), svg("path", { d: "M3 3v5h5" })));
    const fast = h("button", { type: "button", class: "picker-icon tier", title: "快速", "aria-label": "快速", "aria-pressed": "false", hidden: true },
      svg("svg", { width: 18, height: 18, viewBox: "0 0 24 24", ...stroke }, svg("path", { d: "M13 3 5 13h6l-1 8 8-10h-6Z" })));
    const track = h("input", { type: "range", min: "0", step: "1", "aria-label": "推理强度" });
    const fill = h("i", {}), dots = h("div", { class: "ticks" });
    const rail = h("div", { class: "effort-rail", hidden: true }, fill, dots, track);
    const menu = h("div", { class: "model-menu", role: "menu", "aria-label": "选择模型", hidden: true });
    const older = h("div", { class: "model-menu older", role: "menu", "aria-label": "旧版模型", hidden: true });
    const picker = h("div", { class: "picker" },
      h("div", { class: "picker-head" }, h("span", { class: "picker-side" }, fast), h("div", { class: "picker-value" }, value, caption),
        h("span", { class: "picker-side" }, reset)), rail, menu, older);
    const check = () => svg("svg", { class: "model-check", width: 16, height: 16, viewBox: "0 0 24 24", ...stroke, "stroke-width": 2 }, svg("path", { d: "m5 12.5 4.5 4.5L19 7.5" }));
    const chevron = () => svg("svg", { class: "model-chevron", width: 14, height: 14, viewBox: "0 0 24 24", ...stroke, "stroke-width": 2 }, svg("path", { d: "m9 6 6 6-6 6" }));
    const retires = date => { const m = /^\d{4}-(\d{2})-(\d{2})/.exec(date || ""); return m ? "将于 " + Number(m[1]) + "月" + Number(m[2]) + "日 下线" : ""; };
    let pending = choice;
    api("GET", path).then(({ models }) => {
      const home = models.find(m => m.range) || null;     // “默认”那一项
      let current = null, quick = false;
      const close = () => { menu.hidden = older.hidden = true; caption.setAttribute("aria-expanded", "false"); };
      const paint = () => {
        const point = current && current.options[Number(track.value)];
        if (!point) return;
        const tier = (point.tiers || []).find(t => t.id === "fast");
        if (!tier) quick = false;
        fast.hidden = !tier;
        fast.title = tier ? tier.name + (tier.description ? "（" + tier.description + "）" : "") : "快速";
        fast.setAttribute("aria-pressed", String(quick));
        fast.classList.toggle("on", quick);
        pending = quick ? [point.model, point.effort, "fast"] : [point.model, point.effort];
        picker.classList.toggle("home", !!current.range);
        value.textContent = point.label;
        value.hidden = !!current.range;
        caption.replaceChildren(...[current.range ? point.caption || "" : current.short,
          current.range ? h("span", { class: "picker-level" }, point.label) : null, chevron()].filter(Boolean));
        reset.hidden = !home || current === home;
        track.setAttribute("aria-valuetext", current.title + " " + (point.caption || "") + " " + point.label);
        const fraction = Number(track.value) / Math.max(1, current.options.length - 1);
        fill.style.width = "calc(" + fraction * 100 + "% + " + (14 - 28 * fraction) + "px)";
        [...dots.children].forEach((dot, index) => dot.classList.toggle("on", index <= Number(track.value)));
        notify(true, "");
      };
      const show = (entry, index) => {
        current = entry;
        const options = entry ? entry.options : [];
        rail.hidden = options.length < 2;
        if (!options.length || index < 0 || index >= options.length) {
          current = null;
          notify(false, "");
          value.hidden = false;
          value.textContent = "原设置暂不可用";
          caption.replaceChildren("选择模型", chevron());
          rail.hidden = fast.hidden = reset.hidden = true;
          return;
        }
        track.max = String(options.length - 1);
        track.value = String(index);
        dots.replaceChildren(...options.map(() => h("b", {})));
        paint();
      };
      const choose = entry => { quick = false; show(entry, 0); close(); };
      const row = (title, note, on, click, tail) => h("button", {
        type: "button", role: "menuitemradio", "aria-checked": String(on), class: "model-row" + (on ? " on" : ""), onclick: click },
        h("span", { class: "model-name" }, title, note ? h("small", {}, note) : null), on ? check() : tail || null);
      const draw = () => {
        const main = models.filter(m => !m.legacy), legacy = models.filter(m => m.legacy);
        menu.replaceChildren(...[h("div", { class: "model-menu-title" }, "选择模型"),
          ...main.map(m => row(m.title, retires(m.retires), current === m, () => choose(m))),
          legacy.length ? h("hr", {}) : null,
          legacy.length ? h("button", { type: "button", class: "model-row more" + (legacy.includes(current) ? " on" : ""), "aria-haspopup": "menu",
            onclick: event => { event.stopPropagation(); older.hidden = !older.hidden; } }, h("span", { class: "model-name" }, "旧版模型"), chevron()) : null].filter(Boolean));
        older.replaceChildren(...legacy.map(m => row(m.title, retires(m.retires), current === m, () => choose(m))));
      };
      // 保存的是（模型、档位[、fast]）：同一档在“默认”和单独的模型里都有时按“默认”显示（发出去的请求一样）
      const restore = () => {
        if (!choice) return show(home || models[0] || null, 0);
        quick = choice[2] === "fast";
        const at = entry => entry.options.findIndex(o => o.model === choice[0] && o.effort === choice[1]);
        const entry = [home, ...models].find(m => m && at(m) >= 0);
        if (entry) return show(entry, at(entry));
        const same = models.find(m => m.slug === choice[0]);
        show(same || null, same ? Math.max(0, same.options.findIndex(o => o.effort === choice[1])) : -1);
      };
      caption.onclick = event => {
        event.stopPropagation();
        const open = menu.hidden;
        close();
        if (!open) return;
        draw();
        menu.hidden = false;
        caption.setAttribute("aria-expanded", "true");
      };
      document.addEventListener("click", event => { if (!picker.contains(event.target)) close(); });
      picker.addEventListener("keydown", event => { if (event.key === "Escape") { close(); caption.focus(); } });
      caption.disabled = false;
      fast.onclick = () => { quick = !quick; paint(); };
      reset.onclick = () => { quick = false; show(home, 0); close(); };
      track.oninput = paint;
      restore();
    }).catch(err => { value.textContent = "读取失败"; notify(false, err.message); });
    return { node: picker, get: () => pending };
  }

  function modelCard(choice) {
    const status = h("span", { class: "hint", role: "status" });
    const save = h("button", { class: "btn primary", disabled: true }, "保存");
    const picker = modelPicker(choice, "/models", (ok, text) => { status.textContent = text; save.disabled = !ok; });
    save.onclick = async () => {
      const selected = picker.get();
      save.disabled = true;
      try {
        await api("PUT", "/settings", { model_choice: selected });
        if (picker.get() === selected) status.textContent = "已保存";
      } catch (err) { status.textContent = err.message; }
      finally { save.disabled = false; }
    };
    return h("div", { class: "card" },
      h("div", { class: "card-head" }, h("h2", {}, "默认模型"), status, save),
      h("div", { class: "card-body" }, picker.node));
  }

  // 账号列表里“默认模型”那一格：没单独设就跟着总览里的；设了的读这个账号自己的目录，写成“GPT-6 · 思考”
  function modelCell(a) {
    const own = a.model_choice;
    if (!own) return h("td", {}, h("span", { class: "faint" }, "跟随默认"));
    const text = h("span", {}, own[0]);
    api("GET", "/accounts/" + a.id + "/models").then(({ models }) => {
      for (const m of models) {
        const o = m.options.find(o => o.model === own[0] && o.effort === own[1]);
        if (!o) continue;
        text.textContent = (m.range ? m.title + " · " + (o.caption || "") + " " : m.title + " · ") + o.label + (own[2] === "fast" ? " · 快速" : "");
        return;
      }
    }).catch(() => {});
    return h("td", {}, text);
  }

  async function viewOverview(main) {
    const [data, settings, accounts, keys] = await Promise.all([
      api("GET", "/overview"), api("GET", "/settings"), api("GET", "/accounts"), api("GET", "/keys")]);
    state.accounts = accounts.accounts;
    state.keys = keys.keys;
    const a = data.accounts, t = data.today;
    const rate = t.calls ? Math.round((t.ok / t.calls) * 100) + "%" : "—";
    main.append(head("总览", "今天的调用情况和账号池状态。"));
    main.append(h("div", { class: "grid stats" },
      stat("可用账号", a.usable + " / " + a.total, [a.cooling ? "冷却中 " + a.cooling : null, a.invalid ? "失效 " + a.invalid : null, a.disabled ? "停用 " + a.disabled : null].filter(Boolean).join(" · ") || "全部正常"),
      stat("今天调用", num(t.calls), "输出 " + num(t.out_chars) + " 字"),
      stat("今天成功率", rate, t.calls ? "失败 " + (t.calls - t.ok) + " 次" : "还没有调用"),
      stat("平均首字时间", ms(t.avg_first_ms), "从收到请求到第一个字")));
    main.append(h("div", { class: "model-grid" }, modelCard(settings.model_choice), h("div", { class: "card" },
      h("div", { class: "card-head" }, h("h2", {}, "最近 14 天"),
        h("div", { class: "legend" }, h("span", {}, h("i", { class: "l-ok" }), "成功"), h("span", {}, h("i", { class: "l-bad" }), "失败"))),
      h("div", { class: "card-body" }, dailyChart(data.daily, 14, data.tz_offset)))));
    main.append(h("div", { class: "card" },
      h("div", { class: "card-head" }, h("h2", {}, "最近的失败"), h("a", { href: "#/calls" }, "全部调用记录")),
      callsTable(data.recent_errors, true)));
    main.append(h("div", { class: "card" },
      h("div", { class: "card-head" }, h("h2", {}, "运行设置"), h("span", { class: "faint" }, "改这些要改环境变量后重启")),
      h("div", { class: "card-body" }, h("dl", { class: "kv" },
        h("dt", {}, "版本"), h("dd", {}, "v" + settings.version),
        h("dt", {}, "浏览器指纹"), h("dd", { class: "mono" }, settings.impersonate),
        h("dt", {}, "时区"), h("dd", {}, settings.timezone),
        h("dt", {}, "令牌检查间隔"), h("dd", {}, settings.refresh_interval + " 秒"),
        h("dt", {}, "上传上限"), h("dd", {}, settings.max_upload_mb + " MB"),
        h("dt", {}, "调用记录保留"), h("dd", {}, settings.call_retention_days + " 天"),
        h("dt", {}, "调用密钥"), h("dd", {}, data.keys + " 个")))));
  }

  function stat(label, value, sub) {
    return h("div", { class: "card stat" }, h("div", { class: "stat-label" }, label),
      h("div", { class: "stat-value num" }, value), h("div", { class: "stat-sub" }, sub));
  }

  // ---------- 账号 ----------

  function accountStatus(a) {
    if (!a.enabled) return badge("off", "停用");
    if (a.status === "invalid" || !a.has_access_token) return badge("bad", "失效");
    if (a.cooldown_until > now()) return badge("warn", "冷却到 " + later(a.cooldown_until));
    if (a.status === "error") return badge("bad", "出错");
    return badge("ok", "可用");
  }

  function tokenCell(a) {
    let text = "有效期未知";
    if (a.expires_at) text = a.expires_at > now() ? later(a.expires_at) + "过期" : "已过期";
    return [text, h("span", { class: "sub" }, a.can_refresh ? (a.has_refresh_token ? "refresh token 自动续期" : "session token 自动续期") : "不能自动续期")];
  }

  function quotaCell(a) {
    const box = h("div");
    const refresh = h("button", { class: "btn small", onclick: () => load(true) }, "刷新额度");
    async function load(force) {
      refresh.disabled = true;
      refresh.textContent = "检测中…";
      try {
        const q = await api("GET", "/accounts/" + a.id + "/quota" + (force ? "?refresh=true" : ""));
        if (q.error) throw new Error();
        const rows = q.windows.map(w => {
          const period = w.seconds === 604800 ? "每周" : w.seconds / 3600 + " 小时";
            return h("div", { class: "window-row" },
              h("span", {}, period), h("strong", {}, w.remaining + "%"),
              h("progress", { "aria-label": period + "剩余额度", max: "100", value: String(w.remaining) }),
              w.reset ? h("span", { class: "sub", title: dateText(w.reset, true) }, dateText(w.reset, true).slice(5, 16) + " 重置") : null);
        });
          const notes = [];
          if (q.unlimited || q.balance != null) notes.push("额度 " + (q.unlimited ? "不限" : q.balance));
          if (typeof q.astra === "boolean") notes.push(q.astra ? "Astra 可用" : "Astra 暂不可用");
          if (notes.length) rows.push(h("div", { class: "sub" }, notes.join(" · ")));
        box.replaceChildren(...(rows.length ? rows : ["未提供额度"]));
        box.title = "检测于 " + dateText(q.checked, true);
      } catch {
        box.replaceChildren("检测失败");
      } finally {
        refresh.disabled = false;
        refresh.textContent = "刷新额度";
      }
    }
    if (a.enabled) load(false);
    return h("td", {}, box, refresh);
  }

  async function viewAccounts(main) {
    await loadProxies();
    const data = await api("GET", "/accounts");
    state.accounts = data.accounts;
    main.append(head("账号", "账号池里的 ChatGPT 账号。请求会分给当前空闲的可用账号；接着问的会话固定用原来的账号。",
      h("button", { class: "btn primary", onclick: () => addAccountDialog() }, "添加账号")));
    const card = h("div", { class: "card" });
    main.append(card);
    if (!state.accounts.length) {
      card.append(h("div", { class: "empty" }, "还没有账号。点“添加账号”，粘贴 session JSON 或走 OAuth 登录。"));
      return;
    }
    card.append(h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "账号"), h("th", {}, "套餐"), h("th", {}, "默认模型"), h("th", {}, "剩余额度"), h("th", {}, "状态"), h("th", {}, "令牌"),
        h("th", {}, "出口"), h("th", { class: "right" }, "成功 / 失败"), h("th", {}, ""))),
      h("tbody", {}, state.accounts.map((a) => h("tr", {},
        h("td", {}, h("strong", {}, a.label || a.email || a.id), h("span", { class: "sub" }, a.email && a.label !== a.email ? a.email : a.id)),
        h("td", {}, a.plan ? h("span", { class: "tag" }, a.plan) : h("span", { class: "faint" }, "—")),
        modelCell(a),
        quotaCell(a),
        h("td", {}, accountStatus(a), a.status_note ? h("span", { class: "sub", title: a.status_note }, a.status_note.slice(0, 60)) : null),
        h("td", {}, tokenCell(a)),
        h("td", {}, proxyLabel(a.proxy)),
        h("td", { class: "right num" }, num(a.success) + " / " + num(a.failure), h("span", { class: "sub" }, a.last_used_at ? "用于 " + ago(a.last_used_at) : "还没用过")),
        h("td", {}, h("div", { class: "row-actions" },
          h("button", { class: "btn small", onclick: (e) => checkAccount(a, e.target) }, "检测"),
          a.can_refresh ? h("button", { class: "btn small", onclick: (e) => refreshAccount(a, e.target) }, "续期") : null,
          h("button", { class: "btn small" + (needsLogin(a) ? " primary" : ""), onclick: () => addAccountDialog(a) }, "重新登录"),
          h("button", { class: "btn small", onclick: () => editAccountDialog(a) }, "编辑"),
          h("button", { class: "btn small danger", onclick: () => deleteAccount(a) }, "删除")))))))));
  }

  async function checkAccount(a, button) {
    button.disabled = true;
    button.textContent = "检测中…";
    try {
      const res = await api("POST", "/accounts/" + a.id + "/check");
      const info = res.info || {};
      const lines = [info.email ? "邮箱：" + info.email : null, info.plan ? "套餐：" + info.plan : null,
        info.default_model ? "默认模型：" + info.default_model : null].filter(Boolean);
      await alertBox("账号可以用", lines.join("　") || "令牌有效");
    } catch (err) {
      await alertBox("检测没通过", err.message);
    }
    render();
  }

  async function refreshAccount(a, button) {
    button.disabled = true;
    button.textContent = "续期中…";
    try {
      await api("POST", "/accounts/" + a.id + "/refresh");
    } catch (err) {
      await alertBox("续期失败", err.message);
    }
    render();
  }

  async function deleteAccount(a) {
    if (!(await confirmBox("删除账号？", "删除“" + (a.label || a.email || a.id) + "”。它名下的会话、文件在本服务里就取不到了（ChatGPT 账号本身不受影响）。"))) return;
    await api("DELETE", "/accounts/" + a.id);
    render();
  }

  async function editAccountDialog(a) {
    const label = h("input", { type: "text", value: a.label || "" });
    const note = h("input", { type: "text", value: a.note || "" });
    const proxy = proxyPicker(a.proxy);
    const enabled = h("input", { type: "checkbox" });
    enabled.checked = !!a.enabled;
    const reset = h("input", { type: "checkbox" });
    // 默认模型：套餐不一样的账号可以各设各的；没单独设就跟着总览里的默认模型
    const mode = h("select", {}, h("option", { value: "" }, "跟随总览里的默认模型"), h("option", { value: "own" }, "单独设置"));
    mode.value = a.model_choice ? "own" : "";
    const pickerNote = h("div", { class: "hint", role: "status" });
    const own = h("div", { class: "own-model", hidden: true });
    let picker = null, pickerOk = false;
    const showOwn = () => {
      own.hidden = mode.value !== "own";
      if (own.hidden || picker) return;
      picker = modelPicker(a.model_choice, "/accounts/" + a.id + "/models", (ok, text) => { pickerOk = ok; pickerNote.textContent = text; });
      picker.node.classList.add("in-dialog");
      own.append(picker.node, pickerNote);
    };
    mode.onchange = showOwn;
    showOwn();
    const body = h("div", {}, field("名字", label), field("备注", note), field("出口", proxy, "这个账号的请求走哪个出口；选“默认出口”就跟着代理页的设置。"),
      h("div", { class: "field" }, h("span", {}, "默认模型"), mode, h("div", { class: "hint" }, "请求没指定模型时，分到这个账号就用这里选的。"), own),
      h("label", { class: "switch field" }, enabled, "启用这个账号"),
      a.status !== "ok" || a.cooldown_until > now() ? h("label", { class: "switch field" }, reset, "清除失效 / 冷却状态") : null);
    const ok = await dialog({ title: "编辑账号", body, ok: "保存", onOk: async () => {
      const patch = { label: label.value, note: note.value, enabled: enabled.checked, reset: reset.checked };
      const p = proxy.getValue();
      if (p !== null) patch.proxy = p;
      if (mode.value === "own") {
        if (!pickerOk) throw new Error("这个账号的模型目录还没读出来，稍后再试");
        patch.model_choice = picker.get();
      } else if (a.model_choice) patch.model_choice = null;
      await api("PATCH", "/accounts/" + a.id, patch);
    } });
    if (ok) render();
  }

  // 令牌失效、过期，或者续期不了：要重新登录才能接着用
  function needsLogin(a) {
    return a.status === "invalid" || !a.has_access_token || (a.expires_at > 0 && a.expires_at <= now());
  }

  // 添加账号；带上 target 是给这个账号重新登录（只换令牌，名字、出口、默认模型和名下的会话都留着）
  async function addAccountDialog(target) {
    const tabs = h("div", { class: "seg-control", role: "tablist" });
    const paste = pastePane(target);
    const oauth = oauthPane(target);
    let mode = "paste";
    const panes = { paste, oauth };
    const body = h("div", {}, tabs, paste.el, oauth.el);
    [["paste", "粘贴凭证"], ["oauth", "OAuth 登录"]].forEach(([key, text]) => {
      const b = h("button", { type: "button", role: "tab", "aria-selected": key === mode ? "true" : "false" }, text);
      b.addEventListener("click", () => {
        mode = key;
        [...tabs.children].forEach((x) => x.setAttribute("aria-selected", x === b ? "true" : "false"));
        paste.el.classList.toggle("hidden", key !== "paste");
        oauth.el.classList.toggle("hidden", key !== "oauth");
      });
      tabs.append(b);
    });
    oauth.el.classList.add("hidden");
    const result = await dialog(target
      ? { title: "重新登录", desc: "给“" + (target.label || target.email || target.id) + "”换一套新的令牌。名字、出口、默认模型和它名下的会话都不变。",
          body, ok: "重新登录", wide: true, onOk: () => panes[mode].submit() }
      : { title: "添加账号", body, ok: "添加", wide: true, onOk: () => panes[mode].submit() });
    if (result && result.account) {
      try { await api("POST", "/accounts/" + result.account.id + "/check"); } catch (_) { /* 检测失败也先加上，列表里会显示原因 */ }
      render();
    }
  }

  function pastePane(target) {
    const kind = h("select", {},
      h("option", { value: "auto" }, "自动识别"),
      h("option", { value: "session" }, "session JSON（chatgpt.com/api/auth/session）"),
      h("option", { value: "access_token" }, "只有 access token"),
      h("option", { value: "refresh_token" }, "只有 refresh token"),
      h("option", { value: "codex" }, "Codex 的 auth.json"));
    const payload = h("textarea", { placeholder: "{\"user\": {…}, \"accessToken\": \"eyJ…\", …}", spellcheck: "false" });
    const label = h("input", { type: "text", placeholder: "不填就用邮箱" });
    const proxy = proxyPicker("");
    const el = h("div", {},
      field("凭证类型", kind),
      field("凭证", payload, "推荐：浏览器登录 chatgpt.com 后打开 https://chatgpt.com/api/auth/session ，复制整页内容贴进来。只有 access token 的账号过期后不能自动续期。"),
      target ? null : field("名字", label), target ? null : field("出口", proxy));
    return {
      el,
      submit: async () => {
        if (!payload.value.trim()) throw new Error("请先粘贴凭证");
        if (target) return api("POST", "/accounts", { kind: kind.value, payload: payload.value, account: target.id });
        const res = await api("POST", "/accounts", { kind: kind.value, payload: payload.value, label: label.value, proxy: proxy.getValue() || "" });
        return res;
      },
    };
  }

  function oauthPane(target) {
    const client = h("select", {}, h("option", { value: "platform" }, "OpenAI 平台登录（推荐）"), h("option", { value: "codex" }, "Codex 登录"));
    const email = h("input", { type: "text", placeholder: "可选：预先填好登录邮箱", value: (target && target.email) || "" });
    const linkBox = h("div", { class: "hidden" });
    const callback = h("textarea", { placeholder: "登录后浏览器跳转到的整段地址（…/auth/callback?code=…&state=…）", spellcheck: "false" });
    const label = h("input", { type: "text", placeholder: "不填就用邮箱" });
    const proxy = proxyPicker("");
    let flow = "";
    const genBtn = h("button", { class: "btn", type: "button" }, "生成授权链接");
    genBtn.addEventListener("click", async () => {
      genBtn.disabled = true;
      try {
        const res = await api("POST", "/oauth/start", { client: client.value, email: email.value });
        flow = res.flow;
        const open = h("a", { class: "btn primary", href: res.url, target: "_blank", rel: "noopener noreferrer" }, "打开授权页");
        const copyBtn = h("button", { class: "btn", type: "button", onclick: (e) => copy(res.url, e.target) }, "复制链接");
        linkBox.textContent = "";
        linkBox.append(
          h("ol", { class: "oauth-steps" },
            h("li", {}, target ? "点“打开授权页”，在新标签页登录这个 ChatGPT 账号（" + (target.email || target.label || target.id) + "）。"
              : "点“打开授权页”，在新标签页登录要添加的 ChatGPT 账号。"),
            h("li", {}, "登录完浏览器会跳到 " + res.redirect_uri + "（页面打不开或报错都没关系）。"),
            h("li", {}, "立刻把地址栏里的整段地址复制下来，贴到下面。链接 15 分钟内有效。")),
          h("div", { class: "inline" }, open, copyBtn), h("div", { class: "link-box" }, res.url));
        linkBox.classList.remove("hidden");
      } catch (err) {
        await alertBox("生成失败", err.message);
      } finally {
        genBtn.disabled = false;
      }
    });
    const el = h("div", {},
      field("登录方式", client),
      field("邮箱", email),
      h("div", { class: "field" }, genBtn),
      linkBox,
      field("回调地址", callback, target ? "换令牌走这个账号现在的出口（" + proxyLabel(target.proxy) + "）。" : null),
      target ? null : field("名字", label), target ? null : field("出口", proxy, "换令牌和以后的请求都走这个出口。"));
    return {
      el,
      submit: async () => {
        if (!flow) throw new Error("先生成授权链接并登录");
        if (!callback.value.trim()) throw new Error("请把跳转后的地址贴进来");
        if (target) return api("POST", "/oauth/finish", { flow, callback: callback.value.trim(), account: target.id });
        return api("POST", "/oauth/finish", { flow, callback: callback.value.trim(), label: label.value, proxy: proxy.getValue() || "" });
      },
    };
  }

  // ---------- 调用密钥 ----------

  async function viewKeys(main) {
    const data = await api("GET", "/keys");
    state.keys = data.keys;
    main.append(head("调用密钥", "调用 /v1 和 /api 接口时放在请求头 Authorization: Bearer <密钥>。密钥只在新建时显示一次。",
      h("button", { class: "btn primary", onclick: createKey }, "新建密钥")));
    const card = h("div", { class: "card" });
    main.append(card);
    if (data.env_keys) {
      card.append(h("div", { class: "card-head" }, h("span", { class: "muted" }, "另外还有 " + data.env_keys + " 个密钥来自环境变量 CRA_API_KEYS（这里不显示）。")));
    }
    if (!state.keys.length) {
      card.append(h("div", { class: "empty" }, "还没有密钥。"));
      return;
    }
    card.append(h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "名字"), h("th", {}, "密钥"), h("th", {}, "状态"), h("th", { class: "right" }, "调用次数"),
        h("th", {}, "最近使用"), h("th", {}, "创建"), h("th", {}, ""))),
      h("tbody", {}, state.keys.map((k) => h("tr", {},
        h("td", {}, h("strong", {}, k.name)),
        h("td", { class: "mono" }, k.preview),
        h("td", {}, k.enabled ? badge("ok", "启用") : badge("off", "停用")),
        h("td", { class: "right num" }, num(k.uses)),
        h("td", {}, ago(k.last_used_at)),
        h("td", {}, dateText(k.created_at)),
        h("td", {}, h("div", { class: "row-actions" },
          h("button", { class: "btn small", onclick: () => renameKey(k) }, "改名"),
          h("button", { class: "btn small", onclick: async () => { await api("PATCH", "/keys/" + k.id, { enabled: !k.enabled }); render(); } }, k.enabled ? "停用" : "启用"),
          h("button", { class: "btn small danger", onclick: () => deleteKey(k) }, "删除")))))))));
  }

  async function createKey() {
    const name = h("input", { type: "text", placeholder: "比如：我的网站" });
    const res = await dialog({ title: "新建调用密钥", body: field("名字", name, "用来区分是谁在调用，调用记录里按它统计。"), ok: "新建",
      onOk: () => api("POST", "/keys", { name: name.value }) });
    if (!res || !res.secret) return;
    const copyBtn = h("button", { class: "btn small", type: "button", onclick: (e) => copy(res.secret, e.target) }, "复制");
    await dialog({ title: "密钥已创建", desc: "只显示这一次，关掉以后就看不到了。", cancel: null, ok: "我已保存",
      body: h("div", { class: "secret-box" }, h("code", {}, res.secret), copyBtn) });
    render();
  }

  async function renameKey(k) {
    const name = h("input", { type: "text", value: k.name });
    if (await dialog({ title: "改名", body: field("名字", name), ok: "保存", onOk: () => api("PATCH", "/keys/" + k.id, { name: name.value }) })) render();
  }

  async function deleteKey(k) {
    if (!(await confirmBox("删除密钥？", "用“" + k.name + "”这个密钥的调用会立刻失败，不能恢复。"))) return;
    await api("DELETE", "/keys/" + k.id);
    render();
  }

  // ---------- 代理 ----------

  async function viewProxies(main) {
    const data = await loadProxies();
    main.append(head("代理", "访问 chatgpt.com 走的出口。每个账号可以单独选出口，没选的用这里的默认出口。",
      h("button", { class: "btn primary", onclick: addProxy }, "添加代理")));

    const picker = proxyPicker(data.default_proxy, { defaultText: data.env_proxy ? "环境变量 CRA_PROXY（" + data.env_proxy + "）" : "直连（没有设置 CRA_PROXY）" });
    const result = h("p", { class: "proxy-result" });
    const save = h("button", { class: "btn primary", type: "button" }, "保存");
    const test = h("button", { class: "btn", type: "button" }, "测试默认出口");
    save.addEventListener("click", async () => {
      const value = picker.getValue();
      if (value === null) return;
      save.disabled = true;
      try {
        await api("PUT", "/settings", { default_proxy: value });
        result.textContent = "已保存";
      } catch (err) {
        result.textContent = err.message;
      } finally {
        save.disabled = false;
      }
    });
    test.addEventListener("click", async () => {
      test.disabled = true;
      result.textContent = "测试中…";
      try {
        const r = await api("POST", "/proxies/test-direct");
        result.textContent = r.ok ? "能连上 chatgpt.com：" + r.loc + " · " + r.ip + " · " + r.ms + " ms" : "连不上：" + r.error;
      } catch (err) {
        result.textContent = err.message;
      } finally {
        test.disabled = false;
      }
    });
    main.append(h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "默认出口")),
      h("div", { class: "card-body" }, h("div", { class: "proxy-default" }, picker, save, test), result)));

    const card = h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "代理列表")));
    main.append(card);
    if (!state.proxies.length) {
      card.append(h("div", { class: "empty" }, "还没有代理。支持 http、https、socks5、socks5h。"));
      return;
    }
    card.append(h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "名字"), h("th", {}, "地址"), h("th", {}, "上次测试"), h("th", {}, ""))),
      h("tbody", {}, state.proxies.map((p) => h("tr", {},
        h("td", {}, h("strong", {}, p.name)),
        h("td", { class: "mono" }, p.url),
        h("td", {}, p.check_result || "—", p.checked_at ? h("span", { class: "sub" }, ago(p.checked_at)) : null),
        h("td", {}, h("div", { class: "row-actions" },
          h("button", { class: "btn small", onclick: async (e) => {
            e.target.disabled = true;
            e.target.textContent = "测试中…";
            try { await api("POST", "/proxies/" + p.id + "/test"); } catch (err) { await alertBox("测试失败", err.message); }
            render();
          } }, "测试"),
          h("button", { class: "btn small", onclick: () => editProxy(p) }, "编辑"),
          h("button", { class: "btn small danger", onclick: () => deleteProxy(p) }, "删除")))))))));
  }

  async function addProxy() {
    const name = h("input", { type: "text", placeholder: "比如：台湾出口" });
    const url = h("input", { type: "text", placeholder: "http://127.0.0.1:7890 或 socks5://用户:密码@主机:端口" });
    if (await dialog({ title: "添加代理", body: h("div", {}, field("名字", name), field("地址", url)), ok: "添加",
      onOk: () => api("POST", "/proxies", { name: name.value, url: url.value }) })) render();
  }

  async function editProxy(p) {
    const name = h("input", { type: "text", value: p.name });
    const url = h("input", { type: "text", placeholder: "留空保持原来的地址（" + p.url + "）" });
    if (await dialog({ title: "编辑代理", body: h("div", {}, field("名字", name), field("地址", url)), ok: "保存",
      onOk: () => api("PATCH", "/proxies/" + p.id, url.value.trim() ? { name: name.value, url: url.value.trim() } : { name: name.value }) })) render();
  }

  async function deleteProxy(p) {
    if (!(await confirmBox("删除代理？", "用这个代理的账号会改成走默认出口。"))) return;
    await api("DELETE", "/proxies/" + p.id);
    render();
  }

  // ---------- 调用记录 ----------

  const callFilter = { page: 1, ok: "", endpoint: "", key: "", account: "" };

  async function viewCalls(main) {
    const [keys, accounts] = await Promise.all([api("GET", "/keys"), api("GET", "/accounts")]);
    state.keys = keys.keys;
    state.accounts = accounts.accounts;
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(callFilter)) if (v) q.set(k, v);
    const data = await api("GET", "/calls?" + q.toString());
    const sel = (key, options) => {
      const s = h("select", {}, options.map(([v, t]) => h("option", { value: v }, t)));
      s.value = callFilter[key];
      s.addEventListener("change", () => { callFilter[key] = s.value; callFilter.page = 1; render(); });
      return s;
    };
    main.append(head("调用记录", "每次接口调用一条，保留的天数见总览页。"));
    const pages = Math.max(1, Math.ceil(data.total / data.size));
    main.append(h("div", { class: "card" },
      h("div", { class: "card-head" }, h("div", { class: "filters" },
        sel("ok", [["", "全部结果"], ["1", "成功"], ["0", "失败"]]),
        sel("endpoint", [["", "全部接口"], ...Object.entries(ENDPOINTS)]),
        sel("key", [["", "全部密钥"], ["env", "环境变量密钥"], ...state.keys.map((k) => [k.id, k.name])]),
        sel("account", [["", "全部账号"], ...state.accounts.map((a) => [a.id, a.label || a.email || a.id])])),
        h("span", { class: "muted" }, "共 " + num(data.total) + " 条")),
      callsTable(data.calls, false),
      h("div", { class: "pager" }, h("span", {}, "第 " + data.page + " / " + pages + " 页"),
        h("div", { class: "actions" },
          h("button", { class: "btn small", disabled: data.page <= 1, onclick: () => { callFilter.page--; render(); } }, "上一页"),
          h("button", { class: "btn small", disabled: data.page >= pages, onclick: () => { callFilter.page++; render(); } }, "下一页")))));
  }

  // ---------- 用量 ----------

  let usageDays = 14;

  function barList(rows, nameOf) {
    if (!rows.length) return h("div", { class: "empty" }, "没有数据");
    const max = Math.max(1, ...rows.map((r) => r.calls));
    return h("div", { class: "card-body" }, rows.slice(0, 12).map((r) => {
      const fill = h("div", { class: "fill" });
      fill.style.width = Math.max(2, (r.calls / max) * 100) + "%";
      return h("div", { class: "bar-row" }, h("div", { class: "name", title: nameOf(r) }, nameOf(r)),
        h("div", { class: "track" }, fill), h("div", { class: "right num" }, num(r.calls)));
    }));
  }

  async function viewUsage(main) {
    const [data, keys, accounts] = await Promise.all([api("GET", "/usage?days=" + usageDays), api("GET", "/keys"), api("GET", "/accounts")]);
    state.keys = keys.keys;
    state.accounts = accounts.accounts;
    const days = h("select", {}, [7, 14, 30, 90].map((d) => h("option", { value: d }, "最近 " + d + " 天")));
    days.value = String(usageDays);
    days.addEventListener("change", () => { usageDays = Number(days.value); render(); });
    const total = data.daily.reduce((s, d) => s + d.calls, 0);
    const ok = data.daily.reduce((s, d) => s + (d.ok || 0), 0);
    const chars = data.daily.reduce((s, d) => s + (d.out_chars || 0), 0);
    main.append(head("用量", "按天、按密钥、按账号、按模型统计。", days));
    main.append(h("div", { class: "grid stats" },
      stat("调用", num(total), "最近 " + usageDays + " 天"),
      stat("成功", num(ok), total ? Math.round((ok / total) * 100) + "%" : "—"),
      stat("失败", num(total - ok), ""),
      stat("输出字数", num(chars), "")));
    main.append(h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "每天调用"),
      h("div", { class: "legend" }, h("span", {}, h("i", { class: "l-ok" }), "成功"), h("span", {}, h("i", { class: "l-bad" }), "失败"))),
      h("div", { class: "card-body" }, dailyChart(data.daily, usageDays, data.tz_offset))));
    const keyName = (r) => (r.key_id === "env" ? "环境变量密钥" : (state.keys.find((k) => k.id === r.key_id) || {}).name || r.key_id || "—");
    const accName = (r) => { const a = state.accounts.find((x) => x.id === r.account_id); return a ? (a.label || a.email) : r.account_id; };
    main.append(h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "按密钥")), barList(data.by_key, keyName)));
    main.append(h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "按账号")), barList(data.by_account, accName)));
    main.append(h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "按模型")), barList(data.by_model, (r) => r.model || "—")));
    main.append(h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, "失败原因")), barList(data.errors, (r) => r.error_code || "未知")));
  }

  const VIEWS = {
    overview: viewOverview,
    accounts: viewAccounts,
    keys: viewKeys,
    proxies: viewProxies,
    calls: viewCalls,
    usage: viewUsage,
  };

  window.addEventListener("hashchange", render);
  render();
})();

/* ============ 上岸自习室 · 手机版（独立于桌面端 app.js） ============ */
"use strict";

const view = document.getElementById("view");
const $ = (s, el) => (el || document).querySelector(s);
const $$ = (s, el) => [...(el || document).querySelectorAll(s)];
/* 异步渲染守卫：请求返回时本页可能已被切走（box 脱离文档）。token 只能防
   「同页重复进入」，防不住「离开本页」——必须同时看 box 是否还在文档里，
   否则会向已卸载的 DOM 写 innerHTML/onclick 抛 TypeError（切页竞态）。 */
const live = (box, tok, cur) => !!box && box.isConnected && tok === cur;
const esc = s => String(s ?? "").replace(/[&<>"']/g,
  c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

/* ---------- 富文本净化（题库内容不可信） ----------
   白名单重建实现已收敛到 /shared/sanitize.js（桌面与移动共用一份），由 index.html
   在本文件之前加载；这里只保留 rawHtml() 调用点，不要再把实现复制回来。 */

const rawHtml = s => sanitizeHtml(s);

/* ---------- 建议7：新模块「内容建设中」统一空状态 ----------
   新模块（面试 / 时政）的表可能是空的：被清库、迁移未完成、首次播种失败等。
   这时页面不该只剩空白——要明确说明「不是坏了，是还没内容」，并给出可点的
   替代入口。desc 传可信字面量（允许内含 <br> 等标记）。 */
function emptyState(title, desc, links) {
  const btns = (links || []).map(([label, href]) =>
    `<a class="btn btn-primary" href="${href}" style="margin:4px 6px 0 0">${esc(label)}</a>`).join("");
  return `<div class="empty-state" style="text-align:center;padding:26px 14px">
    <div style="line-height:1;margin-bottom:10px">${UiIcon.svg("pen", 28)}</div>
    <h3 style="margin:0 0 9px;font-size:calc(15px * var(--fs))">${esc(title)}</h3>
    <p class="muted" style="font-size:calc(13px * var(--fs));line-height:1.85;margin:0">${desc}</p>
    ${btns ? `<div style="margin-top:13px">${btns}</div>` : ""}
  </div>`;
}

/* N3 考试倒计时横幅：日期为空 / 天数未知时不渲染（返回空串）。
   分区间配色：>30 墨色 / 8~30 靛蓝 / 1~7 朱砂 / 当天 朱砂 / 过期 灰墨。 */
function countdownBanner(examDate, daysLeft) {
  if (!examDate || daysLeft === null || daysLeft === undefined) return "";
  const n = Number(daysLeft);
  if (!Number.isFinite(n)) return "";
  const cls = n < 0 ? "cd-over" : n === 0 ? "cd-today" : n <= 7 ? "cd-soon" : n <= 30 ? "cd-mid" : "cd-far";
  let big, unit, tip;
  if (n < 0) { big = String(-n); unit = "天前已考"; tip = `${examDate} · 点右侧更新下次考试日期`; }
  else if (n === 0) { big = "今天"; unit = "考试"; tip = `${examDate} · 沉着应考，稳住节奏`; }
  else { big = String(n); unit = "天后考试"; tip = `${examDate} · 先完成今日任务`; }
  const go = n < 0 ? "更新日期" : "今日任务";
  return `<div class="countdown ${cls}">
      <span class="cd-n">${esc(big)}</span>
      <div class="cd-tx"><b>${unit}</b><div class="muted">${esc(tip)}</div></div>
      <a class="cd-go" href="#/plan">${go}</a>
    </div>`;
}

/* N5/N4/G2/G3/G4/N1/N2 共享逻辑（主题、字号、目标环、笔记、翻页、草稿、提醒）
   已收敛到 /shared/core.js，由 index.html 在本文件之前加载；桌面与移动共用一份，
   不要再把实现复制回本文件。 *//* 实体还原 restoreEntities() 由 /shared/sanitize.js 提供（先于本文件加载）。

   安全富文本：保留题面自带的白名单 HTML（公式/排序图片、表格、上下标等），
   其余全部转义；事件属性与 javascript: 协议一律剔除。 */
const RICH_OPEN = /<(p|br|img|table|thead|tbody|tr|td|th|div|span|sub|sup)(\s[^<>]*?)?\s*\/?>/gi;
const RICH_CLOSE = /<\/(p|table|thead|tbody|tr|td|th|div|span|sub|sup)>/gi;
function rich(s) {
  s = String(s ?? "");
  const stash = [];
  const keep = m => {
    let tag = m.replace(/\son\w+\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)/gi, " ");
    tag = tag.replace(/javascript:/gi, "");
    stash.push(tag);
    return "\u0001" + (stash.length - 1) + "\u0002";
  };
  s = s.replace(RICH_OPEN, keep).replace(RICH_CLOSE, keep);
  s = esc(s);
  // 题库原文自带的实体（如不等式 x&gt;1、R&amp;D）：esc 后变成 &amp;gt; / &amp;amp;，
  // 若原样输出，浏览器会把它们当普通文本显示成 "&gt;" "&amp;" —— 看起来就是乱码。
  // 这里还原成实体本身，浏览器再按原文渲染成 > 与 &。与桌面端 md() 的实体还原通道一致。
  s = restoreEntities(s);
  return s.replace(/\u0001(\d+)\u0002/g, (_, i) => stash[+i]);
}

/* ============ 趣味功能：本地偏好 / 连对 / 音效 / 撒花 / 番茄钟 ============ */

const Pref = {
  get(k, d) {
    try { const v = localStorage.getItem("g:" + k); return v == null ? d : JSON.parse(v); }
    catch (e) { return d; }
  },
  set(k, v) { try { localStorage.setItem("g:" + k, JSON.stringify(v)); } catch (e) {} },
};

/* G8 桌面小组件：把「考试日期 + 今日计划完成度」推给原生快照。
   小组件跑在 launcher 进程里，读不到 Python/SQLite，只能靠 APP 主动推；
   网页版没有原生桥，直接静默跳过。
   （刻意放在 N2 提醒块之外：N2 有「双端逐字节一致」校验，桌面端不需要这段。） */
function syncWidget(examDate, done, total) {
  const n = window.GoshorNative;
  if (!n || !n.syncWidget) return;
  try {
    n.syncWidget(examDate || "", done | 0, total | 0);
    // 记下上次推送的完成度：设置页只改考试日期时要沿用，不能把进度推成 0
    Pref.set("widget_done", done | 0);
    Pref.set("widget_total", total | 0);
  } catch (e) { /* 忽略 */ }
}

/* ---- F-6 音效（WebAudio 实时合成，不打包音频文件） ---- */
const Snd = {
  ctx: null,
  ensure() {
    if (!this.ctx) {
      try { this.ctx = new (window.AudioContext || window.webkitAudioContext)(); }
      catch (e) { return null; }
    }
    if (this.ctx.state === "suspended") this.ctx.resume();
    return this.ctx;
  },
  get on() { return Pref.get("sound", true); },
  tone(freq, dur, type = "sine", gain = .12, when = 0) {
    const c = this.ensure(); if (!c || !this.on) return;
    const o = c.createOscillator(), g = c.createGain();
    o.type = type; o.frequency.value = freq;
    o.connect(g); g.connect(c.destination);
    const t = c.currentTime + when;
    g.gain.setValueAtTime(gain, t);
    g.gain.exponentialRampToValueAtTime(.0001, t + dur);
    o.start(t); o.stop(t + dur);
  },
  noise(dur = .25, gain = .1) {
    const c = this.ensure(); if (!c || !this.on) return;
    const n = Math.floor(c.sampleRate * dur);
    const buf = c.createBuffer(1, n, c.sampleRate), d = buf.getChannelData(0);
    for (let i = 0; i < n; i++) d[i] = (Math.random() * 2 - 1) * (1 - i / n);
    const src = c.createBufferSource(); src.buffer = buf;
    const f = c.createBiquadFilter(); f.type = "highpass"; f.frequency.value = 1100;
    const g = c.createGain(); g.gain.value = gain;
    src.connect(f); f.connect(g); g.connect(c.destination); src.start();
  },
  start() { this.noise(.28, .11); },
  warn() { this.tone(880, .16); this.tone(660, .28, "sine", .1, .2); },
  pop() { this.tone(620, .07, "triangle", .07); },
};

/* ---- F-1 连对 streak（断一次清零，每 10 连对撒花） ---- */
const Streak = {
  _read() {
    const day = new Date().toDateString();
    let s = Pref.get("stk", { day: "", n: 0 });
    if (s.day !== day) s = { day, n: 0 };
    return s;
  },
  hit() {
    const s = this._read(); s.n++; Pref.set("stk", s);
    if (s.n % 10 === 0) confetti();
    return s.n;
  },
  reset() { Pref.set("stk", { day: new Date().toDateString(), n: 0 }); },
  get n() { return this._read().n; },
};

/* 统一记录做题结果：对 → 连对+音效；错 → 连对清零；null（题库缺答案）→ 不奖惩 */
function noteResult(correct) {
  if (correct === true) { Streak.hit(); Snd.pop(); }
  else if (correct === false) Streak.reset();
}

/* 轻量撒花（纯 DOM/CSS） */
function confetti(n = 42) {
  const box = document.createElement("div");
  box.className = "confetti-box";
  document.body.appendChild(box);
  const colors = ["#b3402f", "#c98a2e", "#5e7a5a", "#43546b"];
  for (let i = 0; i < n; i++) {
    const p = document.createElement("i");
    p.style.left = Math.random() * 100 + "vw";
    p.style.background = colors[i % colors.length];
    p.style.animationDuration = (1.5 + Math.random() * 1.3) + "s";
    p.style.animationDelay = (Math.random() * .3) + "s";
    if (i % 3 === 0) p.style.borderRadius = "50%";
    box.appendChild(p);
  }
  setTimeout(() => box.remove(), 3300);
}

/* ---- F-2 称号系统 ---- */
const RANKS = [
  [0, "尚未入列"], [100, "上岸学徒"], [300, "苦海战考生"],
  [800, "题海划桨人"], [1500, "卷海弄潮儿"], [3000, "岸上候补生"],
  [5000, "题海老炮"],
];
function gameRank(n) {
  let t = RANKS[0][1];
  for (const [k, v] of RANKS) if (n >= k) t = v;
  return t;
}

/* ---- U-1 番茄钟（做题时悬浮，自动计时，按 30s 落库专注时长） ---- */
const Pomo = {
  el: null, sec: 0, flushed: 0, on: false, h: null, last: 0,
  fmt(s) {
    const m = Math.floor(s / 60), x = s % 60;
    return (m < 10 ? "0" : "") + m + ":" + (x < 10 ? "0" : "") + x;
  },
  mount() {
    if (!Pref.get("pomo", true)) return;
    if (!this.el) {
      this.el = document.createElement("div");
      this.el.className = "pomo";
      this.el.title = "点击暂停/继续";
      this.el.onclick = () => this.toggle();
      document.body.appendChild(this.el);
    }
    this.el.style.display = "";
    this.sec = 0; this.flushed = 0; this.on = true;
    this.last = Date.now();
    this.el.classList.remove("paused");
    this.draw();
    clearInterval(this.h);
    this.h = setInterval(() => this.tick(), 1000);
  },
  unmount() {
    if (this.el) this.el.style.display = "none";
    clearInterval(this.h);
    this.flush(true);
  },
  tick() {
    if (!this.on) return;
    const now = Date.now();
    this.sec += Math.round((now - this.last) / 1000);
    this.last = now;
    if (this.sec % 25 === 0) this.flush();
    if (this.sec > 0 && this.sec % (25 * 60) === 0) {
      toast("一个番茄完成，起来喝口水");
      Snd.warn();
    }
    this.draw();
  },
  flush(force) {
    const due = this.sec - this.flushed;
    if (due < 10 && !force) return;
    this.flushed = this.sec;
    if (due > 0) api("/api/focus/add", { seconds: due }).catch(() => {});
  },
  toggle() {
    this.on = !this.on;
    if (this.on) this.last = Date.now();
    this.el.classList.toggle("paused", !this.on);
    this.draw();
  },
  draw() {
    this.el.textContent = this.fmt(this.sec) + (this.on ? "" : " 暂停");
  },
};

/* ---- U-7 大字模式（已并入 N4 字号四档）：开机即应用 ----
   保留此函数名是为了兼容既有调用点；真正的档位逻辑在 FontSize 块里，
   CSS 也从 body.bigfont/.smallfont 类改成 <html data-fontsize> + 变量。 */
function applyFontSize() {
  FontSize.apply();
}

function toast(msg, ms = 1800) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove("show"), ms);
}

async function api(path, body) {
  const opt = body
    ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }
    : {};
  const r = await fetch(path, opt);
  if (!r.ok) {
    let msg = `${r.status}`;
    try { msg = (await r.json()).detail || msg; } catch (e) {}
    throw new Error(msg);
  }
  return r.json();
}

/** 登录/注册成功后进入首页 */
function enterApp(me) {
  ME = me;
  if (location.hash === "#/home") route();
  else location.hash = "#/home";
}

/* ---------- 路由 ---------- */

const TITLES = { training: "练习中心", "review-center": "复习巩固", knowledge: "知识资料", reports: "学习报告", manage: "题库管理", summary: "学习总览",
  home: "上岸自习室", practice: "刷题", review: "复习", me: "我的",
  run: "做题中", login: "登录", register: "注册", all: "全部功能",
  report: "周报", history: "做题记录", paper: "组卷", logic: "判断专项",
  formula: "列式专项", wordfill: "词语填空", speed: "速算",
  essay: "申论综应", topics: "同材五问", wenxian: "科技文献", shizheng: "时政", grade: "AI 批改",
  "zy-notes": "综应考点",
  "xc-notes": "行测速查",
  "sl-notes": "申论速查",
  kb: "知识点综合",
  argument: "论证评价", "argument-quiz": "辨析快练", "ai-ask": "AI 答疑",
  wrong: "错题本", marks: "收藏", cards: "辨析卡", notes: "我的笔记",
  search: "搜题", doubts: "疑点", import: "导入", settings: "设置",
  mydocs: "我的题库",
  mastery: "掌握度",
  plan: "学习计划",
  interview: "面试模拟",
  guide: "引导讲题",
  share: "分享 PK",
  help: "使用指南",
};
const AUTH_PAGES = ["login", "register"];

/* 全部功能中枢：5 组（与桌面导航一致）。条目：[路由, 图标, 名称, 说明] */
const HUB = StudyLayout.groups.map(g => ({group:g.title,items:g.items.map(it=>[it.route,UiIcon.route(it.route),it.title,it.desc])}));
HUB.find(g=>g.group==="题库管理").items.push(["mydocs",UiIcon.svg("list",22),"我的题库","导入的私有题目"]);

/* 别名：同一手机页面承载多个桌面功能 */
const ALIAS = {
  paper: "practice", logic: "practice", formula: "practice",
  wrong: "review", marks: "review",
};

/* 所有桌面功能均已移植 */
const TODO_ROUTES = [];

let ME = null;
let mFacetsCache = null;
let mKaodianTreeCache = null;   // 练习页「判断推理」考点树：题库不变时复用，避免每次切页重拉
function clearStaticCaches() { mFacetsCache = null; mKaodianTreeCache = null; }

/* 页面/题目切入动画：重排后重播，毫秒级、无白屏 */
function animIn(el) {
  el.classList.remove("page-in");
  void el.offsetWidth;
  el.classList.add("page-in");
}

function routeLoadingMarkup(name) {
  const label = TITLES[name] || "上岸自习室";
  return `<div class="route-skeleton" aria-live="polite" aria-label="正在加载${esc(label)}"><div class="route-skeleton-head"><span class="route-skeleton-title">${esc(label)}</span><span class="route-spinner" aria-hidden="true"></span></div><div class="route-skeleton-line wide"></div><div class="route-skeleton-line"></div><div class="route-skeleton-block"></div></div>`;
}

/* 页面级定时器登记：切页时统一清理，避免旧页面回调操作已移除的 DOM。
   注意：番茄钟（Pomo）是跨页计时器，不登记于此。 */
const activeTimers = [];
function safeTimeout(fn, delay) {
  const id = setTimeout(() => {
    const idx = activeTimers.indexOf(id);
    if (idx > -1) activeTimers.splice(idx, 1);
    fn();
  }, delay);
  activeTimers.push(id);
  return id;
}
function safeInterval(fn, delay) {
  const id = setInterval(fn, delay);
  activeTimers.push(id);
  return id;
}
function clearAllTimers() {
  activeTimers.forEach(id => { clearTimeout(id); clearInterval(id); });
  activeTimers.length = 0;
}

/* 路由代次：每次切页自增。异步渲染函数在 await 返回后先查 routeAlive()，
   代次已变就丢弃本次写入——否则慢接口（首页 stats/study-plan、练习页 facets 等）
   晚到时会把用户已经切到的新页面覆盖回旧页面（表现为「点不动 / 闪回旧页」）。 */
let routeSeq = 0;
const routeAlive = seq => seq === routeSeq;

function route() {
  const mySeq = ++routeSeq;
  closeGuide(true);   // 引导蒙层只服务首页，切换页面即收起
  clearHintBar();     // 操作速记只服务答题场景，切页即收起（不记为已看）
  inRun = false;
  DraftPaper.leave();   // N1：切页前把草稿强制落盘（放在 clearAllTimers 之前）
  clearAllTimers();   // 先清旧页面遗留的定时器，再渲染新页面
  draftClearTimers(); // N1：清掉草稿心跳（leave 已停本页心跳，这里兜底清残留）
  const h = location.hash || "#/home";
  const hParts = h.replace(/^#\//, "").split("/");
  const name = hParts[0] || "home";
  const arg = hParts.length > 1 ? decodeURIComponent(hParts.slice(1).join("/")) : "";
  const isAuth = AUTH_PAGES.includes(name);
  $("#tabbar").style.display = isAuth ? "none" : "";
  const tabName = ALIAS[name] || name;
  const activeTab = StudyLayout.mobileTabFor(name);
  // UX-01：活动标签同时落 aria-current，读屏可播报「当前页」
  $$("#tabbar a").forEach(a => {
    const on = a.dataset.tab === activeTab;
    a.classList.toggle("active", on);
    if (on) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  $("#mTitle").textContent = TITLES[name] || "上岸自习室";
  // 每日一题为可选热身：不再拦截学习页面，用户可直接进入练习、复习或资料页
  // 游客提示条：游客身份且不在登录/注册页
  $("#guestBar").hidden = !(ME && ME.isGuest && !isAuth);
  window.scrollTo(0, 0);
  document.onkeydown = null;
  // 入场动画必须在渲染完成后播放：否则等待接口期间旧页面会先淡入，
  // 新内容替换时再闪一次（用户感知为“闪两次再跳转”）
  const go = ROUTES[tabName] || renderHome;
  view.innerHTML = routeLoadingMarkup(name);
  view.classList.add("route-loading");
  Promise.resolve(go(arg))
    .then(() => {
      if (mySeq !== routeSeq) return;   // 旧路由的渲染迟到：不动新页面
      view.classList.remove("route-loading"); animIn(view);
    })
    .catch(e => {
      if (mySeq !== routeSeq) return;
      view.classList.remove("route-loading");
      view.innerHTML = `<div class="card">加载失败：${esc(e.message)}<br><br>
        <button class="btn btn-block" onclick="route()">重试</button></div>`;
    });
}
window.addEventListener("hashchange", route);

/* U-8 操作速记条：首次进入答题场景时出现，可关闭；关闭后焦点回到主内容 */
function mountHintBar() {
  if (Pref.get("hintseen", "") === todayStr()) return;
  if (document.querySelector(".hint-bar")) return;
  const opener = document.activeElement;
  const bar = document.createElement("div");
  bar.className = "hint-bar";
  bar.setAttribute("role", "status");
  bar.innerHTML = `<span>操作速记：点选项直接判分 → 自动下一题　·　蒙的　·　跳过　·　计时暂停</span>
    <button type="button" class="hint-close" id="hintClose" aria-label="关闭操作速记">${UiIcon.svg("close", 14)}</button>`;
  document.body.appendChild(bar);
  document.body.classList.add("hint-on");
  $("#hintClose", bar).onclick = () => {
    Pref.set("hintseen", todayStr());
    clearHintBar();
    if (opener && opener.isConnected && opener !== document.body
        && opener !== document.documentElement && typeof opener.focus === "function") {
      try { opener.focus(); return; } catch (e) { /* 兜底到主内容 */ }
    }
    const v = document.getElementById("view");
    if (v) {
      v.tabIndex = -1;
      try { v.focus({ preventScroll: true }); } catch (e) { v.focus(); }
    }
  };
}

function clearHintBar() {
  const bar = document.querySelector(".hint-bar");
  if (bar) bar.remove();
  document.body.classList.remove("hint-on");
}

async function boot() {
  applyFontSize();
  Theme.init();   // N5：把主题落到 <html>（<head> 内联脚本已先跑一次，这里是兜底 + 订阅系统切换）
  FontSize.init();   // N4：把字号/行高偏好落到 <html>
  FontFace.init();   // N9：把字体偏好落到 <html>
  // N2 学习提醒：先水合偏好再启动网页版轮询（APP 内 start() 会自动让位原生）
  await hydrateReminderPref();
  ReminderWeb.start();
  try {
    ME = await api("/api/auth/me");
  } catch (e) {
    view.innerHTML = `<div class="card">启动失败：${esc(e.message)}<br><br>
      <button class="btn btn-primary btn-block" onclick="location.reload()">重试</button></div>`;
    return;
  }
  // 游客首次进入 → 登录页（可一键游客继续）；已登录 → 首页
  if (ME.isGuest && (!location.hash || location.hash === "#/")) {
    location.hash = "#/login";
  } else {
    route();
  }
}

// 做题页不改 hash，再次点击当前 tab 时强制重新渲染（退出做题覆盖页）
$$("#tabbar a").forEach(a => a.addEventListener("click", () => {
  if (a.getAttribute("href") === location.hash) setTimeout(route, 0);
}));

/* ---------- 做题运行状态与返回 ---------- */

let inRun = false;
let PENDING_CARDS_DUE = false;
let runFrom = "";

/** 退出做题流，回到来源页（默认刷题页） */
function exitRun() {
  inRun = false;
  clearHintBar();
  DraftPaper.leave();   // N1：离开做题页前把草稿强制落盘
  NoteBox.flush();      // G3：未保存的笔记先落库
  if (window.__goshorVolume) { try { delete window.__goshorVolume; } catch (e) { window.__goshorVolume = null; } }
  Pomo.unmount();
  const name = (runFrom || "").replace(/^#\//, "").split("/")[0];
  const hasRoute = name && (ROUTES[ALIAS[name] || name]);
  const back = (runFrom && hasRoute && name !== "practice")
    ? runFrom : "#/practice";
  if (location.hash !== back) location.hash = back;
  else route();
}

// 手机硬件返回键（MainActivity 调用）：做题中先退出做题，不退出 App
window.GoshorBack = () => {
  if (!inRun) return false;
  exitRun();
  return true;
};

/** N1 断点续做：从首页/刷题页点「继续」进入做题页（scope 决定是否考场模式） */
function draftResume(scope) {
  const sc = scope === "exam" ? "exam" : "normal";
  runPaper([], {
    resumeScope: sc, examMode: sc === "exam",
    title: sc === "exam" ? "考场模式" : "继续练习",
  });
}

/**
 * 逻辑填空题干里的空只是普通空格（如“ ”或标点旁的空格），在网页里几乎
 * 不可见。仅在“填入/画横线”类题目中，把这种空格替换成可见横线；
 * 定义判断结尾的“是        。”等非填空空格不会被误伤。
 */
function normalizeStem(html) {
  if (!/填入|画横线/.test(html)) return html;
  return html.replace(
    /([\u4e00-\u9fff，、；：“『])([ \t\u00a0\u3000]+)([\u4e00-\u9fff，、；：。！？”』])/g,
    (m, pre, sp, post) => pre + '<span class="wblank"></span>' + post);
}

/* ---------- 登录页 ---------- */

async function renderLogin() {
  view.innerHTML = `
    <div class="auth">
      <div class="auth-brand">
        <div class="auth-seal">岸</div>
        <h1>上岸自习室</h1>
        <p>事业单位联考 · C 类备考</p>
      </div>
      <div class="card">
        <div class="field">
          <label for="auUser">用户名</label>
          <input id="auUser" autocomplete="username" placeholder="2-20 个字符">
        </div>
        <div class="field">
          <label for="auPw">密码</label>
          <input id="auPw" type="password" autocomplete="current-password" placeholder="至少 6 位">
        </div>
        <div class="form-err" id="auErr"></div>
        <button class="btn btn-primary btn-block" id="auBtn">登 录</button>
        <div class="auth-switch">还没有账号？<a href="#/register">注册新账号</a></div>
      </div>
      <button class="btn btn-block" id="guestBtn">以游客身份继续</button>
      <button class="btn btn-ghost btn-block" id="auRestore" style="margin-top:10px">
        ${UiIcon.html("import", 14)}从备份恢复（重装后找回账号）</button>
      <input type="file" id="auRestoreFile" accept=".zip,application/zip" hidden>
      <div class="auth-profiles" id="auProfiles"></div>
    </div>`;

  const userEl = $("#auUser"), pwEl = $("#auPw"), errEl = $("#auErr");
  const btn = $("#auBtn");

  async function submit() {
    errEl.textContent = "";
    if (!userEl.value.trim()) { errEl.textContent = "请输入用户名"; userEl.focus(); return; }
    if (!pwEl.value) { errEl.textContent = "请输入密码"; pwEl.focus(); return; }
    btn.disabled = true; btn.textContent = "登录中…";
    try {
      enterApp(await api("/api/auth/login",
        { username: userEl.value.trim(), password: pwEl.value }));
    } catch (e) {
      errEl.textContent = e.message;
    } finally {
      btn.disabled = false; btn.textContent = "登 录";
    }
  }
  btn.onclick = submit;
  pwEl.onkeydown = e => { if (e.key === "Enter") submit(); };

  $("#guestBtn").onclick = async () => {
    const b = $("#guestBtn");
    b.disabled = true;
    try { enterApp(await api("/api/auth/logout", {})); }
    catch (e) { errEl.textContent = e.message; b.disabled = false; }
  };

  /* 从备份恢复：整包还原账号与数据，恢复原账号密码直接登录 */
  $("#auRestore").onclick = () => $("#auRestoreFile").click();
  $("#auRestoreFile").onchange = async e => {
    const file = e.target.files[0];
    if (!file) return;
    errEl.textContent = "";
    const b = $("#auRestore");
    b.disabled = true; b.textContent = "正在恢复…";
    try {
      const bytes = new Uint8Array(await file.arrayBuffer());
      let bin = "";
      for (let i = 0; i < bytes.length; i += 0x8000) {
        bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
      }
      const r = await api("/api/backup/import",
                          { name: file.name, data_b64: btoa(bin) });
      if (!r.ok) { errEl.textContent = "恢复失败：" + r.error; return; }
      clearStaticCaches();
      if (r.accounts) {
        toast(`✅ 已恢复 ${r.accounts.length} 个账号（${r.answers} 次作答），请直接登录`);
        renderLogin();  // 刷新本机账号列表
      } else {
        toast("✅ 备份已恢复");
      }
    } catch (e2) {
      errEl.textContent = "恢复失败：" + e2.message;
    } finally {
      b.disabled = false;
      b.textContent = "从备份恢复（重装后找回账号）";
    }
  };

  // 已注册账号快捷填充
  try {
    const r = await api("/api/auth/profiles");
    const items = r.items || [];
    if (items.length) {
      $("#auProfiles").innerHTML =
        `<div class="muted" style="font-size:calc(13px * var(--fs));margin-bottom:6px">本机已有账号，点击填充：</div>` +
        items.map(p => `<span class="chip profile-chip" data-u="${esc(p.username)}">${esc(p.username)}</span>`).join("");
      $$(".profile-chip").forEach(c => c.onclick = () => {
        userEl.value = c.dataset.u;
        pwEl.focus();
      });
    }
  } catch (e) {}
}

/* ---------- 注册页 ---------- */

async function renderRegister() {
  view.innerHTML = `
    <div class="auth">
      <div class="card">
        <h3>注册新账号</h3>
        <div class="field">
          <label for="rgUser">用户名</label>
          <input id="rgUser" autocomplete="username" placeholder="2-20 个字符，不含空格">
        </div>
        <div class="field">
          <label for="rgPw">密码</label>
          <input id="rgPw" type="password" autocomplete="new-password" placeholder="至少 6 位">
        </div>
        <div class="field">
          <label for="rgPw2">确认密码</label>
          <input id="rgPw2" type="password" autocomplete="new-password">
        </div>
        <label class="check"><input type="checkbox" id="rgMigrate" checked>
          把本机游客数据并入新账号</label>
        <div class="form-err" id="rgErr"></div>
        <button class="btn btn-primary btn-block" id="rgBtn">注 册</button>
        <div class="auth-switch">已有账号？<a href="#/login">返回登录</a></div>
      </div>
      <p class="auth-note">账号与学习数据仅保存在本设备，离线可用，不会上传。</p>
    </div>`;

  const btn = $("#rgBtn"), errEl = $("#rgErr");
  btn.onclick = async () => {
    errEl.textContent = "";
    const u = $("#rgUser").value.trim();
    const p = $("#rgPw").value, p2 = $("#rgPw2").value;
    if (u.length < 2) { errEl.textContent = "用户名至少 2 个字符"; return; }
    if (p.length < 6) { errEl.textContent = "密码至少 6 位"; return; }
    if (p !== p2) { errEl.textContent = "两次输入的密码不一致"; return; }
    btn.disabled = true; btn.textContent = "注册中…";
    try {
      enterApp(await api("/api/auth/register", {
        username: u, password: p,
        migrateGuest: $("#rgMigrate").checked,
      }));
      toast("注册成功");
    } catch (e) {
      errEl.textContent = e.message;
    } finally {
      btn.disabled = false; btn.textContent = "注 册";
    }
  };
}

/* ---------- 全部功能中枢 ---------- */

async function renderAll() {
  view.innerHTML = HUB.map(g => `
    <h2 class="sec">${esc(g.group)}</h2>
    <div class="hub-grid">
      ${g.items.map(([r, icon, name, desc]) => `
        <a class="hub-item" href="#/${r}">
          <span class="hub-ico">${icon}</span>
          <span class="hub-tx"><b>${esc(name)}</b><small>${esc(desc)}</small></span>
        </a>`).join("")}
    </div>`).join("");
}

/* ---------- 周报（独立页） ---------- */

/* G1 单题用时分析（手机端）：各模块节奏 + 会做但超时 + 最慢 Top10 */
async function renderTimeAnalysis() {
  view.innerHTML = `<div class="card"><div class="muted">统计中…</div></div>`;
  let d;
  try {
    d = await api("/api/time-analysis");
  } catch (e) {
    view.innerHTML = `<div class="card">统计失败：${esc(e.message)}</div>`;
    return;
  }
  if (!d.has_data) {
    view.innerHTML = `<div class="card"><div class="empty">还没有带用时的作答记录，先去做一组题</div></div>`;
    return;
  }
  const fmt = s => s >= 60 ? `${Math.floor(s / 60)}分${Math.round(s % 60)}秒` : `${s}秒`;
  view.innerHTML = `
    <div class="card">
      <div class="stat-grid" style="grid-template-columns:repeat(3,1fr)">
        <div class="stat"><b>${d.overall.n}</b><span>总作答</span></div>
        <div class="stat"><b>${fmt(d.overall.avg_s)}</b><span>平均单题</span></div>
        <div class="stat"><b style="color:var(--cinnabar)">${d.slow_correct_total}</b><span>会做但超时</span></div>
      </div>
    </div>
    <h2 class="sec">各模块节奏</h2>
    ${d.modules.map(m => {
      const ref = m.suggest_s || m.threshold;
      const ratio = Math.min(100, Math.round(m.avg_s / ref * 100));
      const over = m.avg_s > ref;
      return `<div class="card ta-mod">
        <div class="ta-row"><b>${esc(m.module)}</b><span class="muted">${m.n} 题 · 平均 ${fmt(m.avg_s)} · 中位 ${fmt(m.median_s)}</span></div>
        <div class="ta-bar"><span style="width:${ratio}%;background:${over ? "var(--cinnabar)" : "var(--bamboo)"}"></span></div>
        <div class="muted" style="font-size:calc(12px * var(--fs))">超时 ${m.slow} · 会做但超时 ${m.slow_correct} · 建议 ≤ ${fmt(ref)}</div>
      </div>`;
    }).join("")}
    ${d.slow_correct.length ? `
    <h2 class="sec">${UiIcon.html("clock", 16)}会做但超时</h2>
    <div class="card">${d.slow_correct.map(t => `
      <button type="button" class="ta-item" data-id="${t.doc_id}">
        <span class="ta-main"><b>${esc(t.title)}</b>
          <span class="muted">${esc([t.module, t.kaodian].filter(Boolean).join(" · "))}</span></span>
        <span class="ta-ms">${fmt(t.ms / 1000)}</span>
      </button>`).join("")}</div>` : ""}
    <h2 class="sec">${UiIcon.html("clock", 16)}耗时最长 Top ${d.top_slow.length}</h2>
    <div class="card">${d.top_slow.map((t, i) => `
      <button type="button" class="ta-item" data-id="${t.doc_id}">
        <span class="ta-main"><b>${i + 1}. ${esc(t.title)}${t.slow ? " " + UiIcon.svg("clock", 12) : ""}</b>
          <span class="muted">${esc([t.module].filter(Boolean).join(" · "))} · ${t.correct === null ? "待补" : t.correct ? "答对" : "答错"}</span></span>
        <span class="ta-ms">${fmt(t.ms / 1000)}</span>
      </button>`).join("")}</div>`;
  const ids = d.top_slow.map(t => t.doc_id);
  $$("#view .ta-item").forEach(el => {
    const pos = ids.indexOf(+el.dataset.id);
    el.onclick = () => runPaper(ids.slice(pos >= 0 ? pos : 0));
  });
}

async function renderReport() {
  const rep = await api("/api/report/weekly");
  const s = rep.summary || {};
  const pm = rep.plan_metrics || {};
  const first = pm.first_answer || {};
  const delay = pm.delayed_retest || {};
  const aux = pm.auxiliary || {};
  const rc = pm.retest_completion || {};
  const dev = pm.time_deviation || {};
  const pctTxt = m => m && m.judged ? `${m.ok}/${m.judged}（${Math.round((m.rate || 0) * 1000) / 10}%）` : "暂无记录";
  const todo = rep.todo || [];
  view.innerHTML = `
    <div class="card" id="mRpTodo">
      <h3>本周还需处理什么</h3>
      ${todo.length ? todo.map(t => `
        <div style="padding:7px 0;border-top:1px solid var(--line-soft);font-size:calc(14px * var(--fs))">
          <b>${esc(t.title || "")}</b>：${esc(t.text || "")}
        </div>`).join("") : `<p class="muted" style="margin:0">本周暂无待处理事项，保持节奏。</p>`}
    </div>
    <div class="card">
      <h3>本周诊断（${esc(rep.range || "")}）</h3>
      <div class="stat-grid" style="margin-top:4px">
        <div class="stat"><b>${s.total ?? 0}</b><span>本周做题</span></div>
        <div class="stat"><b>${s.minutes ?? 0}</b><span>分钟 · ${s.days ?? 0} 天</span></div>
      </div>
      <button class="btn btn-sm btn-block" id="mRpToggle" style="margin-top:10px">展开用时与分组明细</button>
    </div>
    <div id="mRpDetail" style="display:none">
      <div class="card">
        <h3>分目标指标</h3>
        <div class="kd-row" style="padding:5px 0"><span class="kn">独立首答正确率</span><span>${pctTxt(first)}</span></div>
        <div class="kd-row" style="padding:5px 0"><span class="kn">延迟独立复测</span><span>${pctTxt(delay)}</span></div>
        <div class="kd-row" style="padding:5px 0"><span class="kn">辅助练习</span><span>${pctTxt(aux)}</span></div>
        <div class="kd-row" style="padding:5px 0"><span class="kn">复测完成率</span><span>${rc.due ? `${rc.submitted}/${rc.due}` : "暂无记录"}</span></div>
        <div class="kd-row" style="padding:5px 0"><span class="kn">任务用时偏差</span><span>${dev.diff === undefined ? "暂无记录" : (dev.diff > 0 ? "+" : "") + dev.diff + " 分钟"}</span></div>
      </div>
      ${(rep.compare || []).length ? `
        <div class="card">
          <h3>模块周对比</h3>
          ${rep.compare.map(m => `
            <div class="kd-row" style="padding:5px 0;border-top:1px solid var(--line-soft)">
              <span class="kn">${esc(m.module)}</span>
              <span>${m.n} 题 · ${m.rate}%${m.d_rate != null ?
                ` <span style="color:${m.d_rate >= 0 ? "var(--green)" : "var(--cinnabar)"}">
                  ${m.d_rate >= 0 ? "↑" : "↓"}${Math.abs(m.d_rate)}</span>` : ""}</span>
            </div>`).join("")}
        </div>` : ""}
      ${(rep.reason_top || []).length ? `
      <div class="card">
        <h3>高频错因 TOP${rep.reason_top.length}</h3>
        ${rep.reason_top.map((r, i) => `
          <div class="kd-row" style="padding:6px 0;border-top:1px solid var(--line-soft)">
            <span class="kn">#${i + 1} ${esc(r.reason)}</span>
            <span style="color:var(--cinnabar)">${r.c} 题</span>
          </div>`).join("")}
      </div>` : ""}
    </div>
    <div class="card">
      <h3>本周建议</h3>
      ${(rep.advice || []).length
        ? rep.advice.map(a => `<div style="padding:7px 0;border-top:1px solid var(--line-soft);font-size:calc(14px * var(--fs))">${esc(a)}</div>`).join("")
        : `<p class="muted" style="margin:0">本周数据不足，先做一套题吧。</p>`}
    </div>`;
  const tgBtn = $("#mRpToggle");
  if (tgBtn) tgBtn.onclick = () => {
    const box = $("#mRpDetail");
    if (!box) return;
    const open = box.style.display !== "none";
    box.style.display = open ? "none" : "block";
    tgBtn.textContent = open ? "展开用时与分组明细" : "收起明细";
  };
}
/* ---------- 占位页（移植中） ---------- */

function makeTodo(name) {
  return async () => {
    view.innerHTML = `
      <div class="card todo-card">
        <h3>${esc(name)}</h3>
        <p class="muted">该功能正在向手机端移植，后续版本即可使用。</p>
        <a class="btn btn-block" href="#/all">返回全部功能</a>
      </div>`;
  };
}

/* ---------- 面试模拟 · AI 考官（2.3） ---------- */

function mIvBar(name, v) {
  const pct = Math.max(0, Math.min(100, Number(v) || 0));
  const color = pct >= 80 ? "var(--green)" : pct >= 60 ? "var(--amber)" : "var(--cinnabar)";
  return `<div class="gr-dim">
    <span class="gr-dim-name">${esc(name)}</span>
    <span class="gr-dim-bar"><i style="width:${pct}%;background:${color}"></i></span>
    <span class="gr-dim-num">${pct}</span></div>`;
}

function mIvResultHtml(d) {
  const total = Number(d.total || 0);
  const color = total >= 80 ? "var(--green)" : total >= 60 ? "var(--amber)" : "var(--cinnabar)";
  const hl = (d.highlights || []).length
    ? `<div class="gr-sec">✅ 亮点</div><ol class="gr-ol">${d.highlights.map(x => `<li>${esc(x)}</li>`).join("")}</ol>` : "";
  const pb = (d.problems || []).length
    ? `<div class="gr-sec">⚠️ 主要问题</div><ol class="gr-ol">${d.problems.map(x => `<li>${esc(x)}</li>`).join("")}</ol>` : "";
  const sg = (d.suggestions || []).length
    ? `<div class="gr-sec">${UiIcon.html("bulb", 14)}改进建议</div><ol class="gr-ol">${d.suggestions.map(x => `<li>${esc(x)}</li>`).join("")}</ol>` : "";
  const ma = d.model_answer
    ? `<div class="gr-sec">${UiIcon.html("book", 14)}高分示范作答</div><div class="iv-model">${esc(d.model_answer)}</div>` : "";
  return `<div class="gr-score">
    <div class="gr-ring">
      <svg width="72" height="72" viewBox="0 0 72 72">
        <circle cx="36" cy="36" r="29" fill="none" stroke="var(--line)" stroke-width="6"/>
        <circle cx="36" cy="36" r="29" fill="none" stroke="${color}" stroke-width="6" stroke-linecap="round"
          stroke-dasharray="${(2 * Math.PI * 29 * Math.max(0, Math.min(1, total / 100))).toFixed(1)} ${(2 * Math.PI * 29).toFixed(1)}"
          transform="rotate(-90 36 36)"/>
        <text x="36" y="41" text-anchor="middle" style="font-size:calc(14px * var(--fs))" font-weight="700" fill="${color}">${Math.round(total)}</text>
      </svg>
    </div>
    <div style="flex:1;min-width:0">
      <div class="gr-score-num">${total} <span>/ 100</span></div>
      ${d.summary ? `<div class="gr-summary">${esc(d.summary)}</div>` : ""}
    </div>
  </div>
  <div class="gr-dims">${mIvBar("内容", d.content)}${mIvBar("逻辑", d.logic)}${mIvBar("表达", d.express)}</div>
  ${hl}${pb}${sg}${ma}`;
}

async function renderInterview() {
  const [qdata, stats, scens, sessHist] = await Promise.all([
    api("/api/interview/questions"),
    api("/api/interview/stats"),
    api("/api/interview/scenarios").catch(() => ({ items: [] })),
    api("/api/interview/sessions").catch(() => ({ items: [] })),
  ]);
  let logs = (await api("/api/interview/logs")).items;
  let sessState = null, sessList = sessHist.items || [];
  let curCat = qdata.categories[0];
  const noQ = !(qdata.categories || []).length;   // 建议7：题目表为空 → 渲染空状态
  let curQ = null, busy = false;
  let timerH = null, timerLeft = 0, timerPhase = "", answerTotal = qdata.answer_seconds;
  // 语音模拟：考官朗读 / 语音作答 / 录音回放。能力不支持时按钮隐藏，
  // 切页统一释放（WebView 里语音听写多半不可用，只在桌面浏览器完整可用）。
  let micH = null, recH = null, recStream = null, recUrl = null;

  function voiceStop() {
    try { if (window.speechSynthesis) window.speechSynthesis.cancel(); } catch (e) {}
    try { if (micH) { micH.onresult = null; micH.onend = null; micH.onerror = null; micH.stop(); } } catch (e) {}
    micH = null;
    try { if (recH && recH.state !== "inactive") recH.stop(); } catch (e) {}
    recH = null;
    try { if (recStream) recStream.getTracks().forEach(t => t.stop()); } catch (e) {}
    recStream = null;
    if (recUrl) { try { URL.revokeObjectURL(recUrl); } catch (e) {} recUrl = null; }
  }
  window.addEventListener("hashchange", voiceStop, { once: true });

  const fmt = s => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  const stopTimer = () => { if (timerH) { clearInterval(timerH); timerH = null; } };
  function tickFn() {
    const box = $("#ivClock");
    if (!box) { stopTimer(); return; }
    box.textContent = `${timerPhase} ${fmt(Math.max(0, timerLeft))}`;
    box.className = "iv-clock" + (timerLeft <= 30 && timerPhase.startsWith("作答") ? " warn" : "");
    if (timerLeft <= 0) {
      stopTimer();
      if (timerPhase.startsWith("作答") && $("#gTipIv")) $("#gTipIv").textContent = "作答时间到，请提交点评";
      return;
    }
    timerLeft--;
  }
  function startTimer(secs, phase) {
    stopTimer(); timerLeft = secs; timerPhase = phase; tickFn();
    timerH = setInterval(tickFn, 1000);
  }

  view.innerHTML = `
    <div class="page-head">
      <h2>面试模拟 · AI 考官</h2>
      <p class="muted">五类结构化面试 · 思考 ${qdata.think_seconds}s + 作答 ${qdata.answer_seconds}s · 内容/逻辑/表达三维点评</p>
    </div>
    <div class="card"><h3 class="sec">练习数据</h3><div id="ivStats"></div></div>
    <div class="card">
      <h3 class="sec">选题</h3>
      ${noQ ? emptyState(
        "面试题库建设中",
        "内置五类结构化面试真题暂未写入数据库（正常情况下首次进入会自动播种）。<br>在恢复之前，可以先用「时政常识」积累素材，或去「组卷」按模块刷题。",
        [["去时政常识", "#/shizheng"], ["去组卷刷题", "#/paper"]])
      : `<div class="chips" id="ivCats" style="margin-bottom:10px"></div>
      <select id="ivSel" class="g-field"></select>
      <button class="btn btn-primary btn-block" id="ivStart" style="margin-top:10px">开始这道题</button>`}
    </div>
    <div class="card" id="ivSess">
      <h3 class="sec">现场回应 · 多轮追问</h3>
      <select id="ivScen" class="g-field"></select>
      <div class="muted" id="ivSessList" style="margin:6px 0;font-size:calc(12px * var(--fs))"></div>
      <div style="display:flex;gap:6px">
        <button class="btn btn-primary" id="ivSessStart" style="flex:1">开始练习</button>
        <button class="btn" id="ivSessResume" hidden>继续上次</button>
      </div>
      <div style="display:flex;gap:8px;align-items:center;margin-top:6px;font-size:calc(12px * var(--fs))">
        <label><input type="checkbox" id="ivTimerChk"/> 计时（练习时长）</label>
        <span class="muted" id="ivSessClock">练习时长未开启</span>
      </div>
      <div id="ivSessBody"></div>
    </div>
    <div id="ivQBox"></div>
    <div id="ivOut"></div>
    <div class="card">
      <h3 class="sec">练习记录</h3>
      <div id="ivLogs"></div>
    </div>`;

  function drawStats() {
    const s = stats;
    $("#ivStats").innerHTML = s.n ? `
      <div class="muted" style="font-size:calc(12.5px * var(--fs));margin-bottom:6px">共 ${s.n} 次 · 内容 ${s.avg_content ?? "—"} · 逻辑 ${s.avg_logic ?? "—"} · 表达 ${s.avg_express ?? "—"}</div>
      ${(s.by_category || []).map(c => mIvBar(c.category + `（${c.n}）`, c.avg)).join("")}`
      : `<p class="muted">还没有练习记录</p>`;
  }
  function drawCats() {
    const counts = Object.fromEntries((qdata.counts || []).map(c => [c.category, c.n]));
    $("#ivCats").innerHTML = qdata.categories.map(c =>
      `<span class="chip ${c === curCat ? "on" : ""}" data-c="${esc(c)}">${esc(c)} ${counts[c] || 0}</span>`).join("");
    $$("#ivCats .chip").forEach(el => el.onclick = () => {
      curCat = el.dataset.c;
      $$("#ivCats .chip").forEach(x => x.classList.toggle("on", x === el));
      drawSel(); stopTimer(); drawQ();
    });
  }
  function drawSel() {
    const list = qdata.items.filter(q => q.category === curCat);
    $("#ivSel").innerHTML = list.map(q =>
      `<option value="${q.id}">${esc(q.question.slice(0, 34))}…</option>`).join("");
    curQ = list[0] || null;
  }
  function drawQ() {
    if (!curQ) { $("#ivQBox").innerHTML = ""; return; }
    $("#ivQBox").innerHTML = `
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
          <span class="tag">${esc(curQ.category)}</span><span id="ivClock" class="iv-clock">未计时</span>
        </div>
        <div style="font-size:calc(14.5px * var(--fs));line-height:1.75;margin:9px 0">${esc(curQ.question)}</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:9px">
          <button class="btn btn-sm" id="ivThink">${UiIcon.html("clock", 14)}思考</button>
          <button class="btn btn-sm" id="ivAnswer">${UiIcon.html("pen", 14)}作答</button>
          <button class="btn btn-sm" id="ivRef">${UiIcon.html("book", 14)}参考思路</button>
          <button class="btn btn-sm" id="ivSpeak">考官朗读</button>
          <button class="btn btn-sm" id="ivMic">语音作答</button>
          <button class="btn btn-sm" id="ivRec">录音回放</button>
        </div>
        <textarea id="ivA" rows="7" placeholder="写下你的作答，或点「语音作答」直接说（建议分点：亮观点 → 分层论证 → 结合岗位表态）"></textarea>
        <div id="ivAudioWrap" style="display:none;margin-top:8px"></div>
        <div id="ivVoiceTip" class="muted" style="margin-top:5px"></div>
        <button class="btn btn-primary btn-block" id="ivGo" style="margin-top:10px">请 AI 考官点评</button>
        <span id="gTipIv" class="muted"></span>
        <div id="ivRefBox" style="display:none;margin-top:10px;padding:9px 11px;background:var(--paper);border-radius:8px;font-size:calc(13px * var(--fs));line-height:1.75"></div>
      </div>`;
    $("#ivThink").onclick = () => startTimer(qdata.think_seconds, "思考");
    $("#ivAnswer").onclick = () => { answerTotal = qdata.answer_seconds; startTimer(qdata.answer_seconds, "作答"); };
    $("#ivRef").onclick = () => {
      const box = $("#ivRefBox");
      box.style.display = box.style.display === "none" ? "" : "none";
      if (box.style.display === "") {
        api("/api/interview/question/" + curQ.id).then(q => {
          box.innerHTML = `<b>参考思路</b><div style="margin-top:5px">${md(q.reference || "（暂无）")}</div>`;
        });
      }
    };
    $("#ivGo").onclick = submit;

    // 语音模拟（与桌面端同口径；WebView 不支持的能力直接隐藏按钮）
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    const canSpeak = "speechSynthesis" in window && typeof SpeechSynthesisUtterance !== "undefined";
    const canRec = !!(navigator.mediaDevices && window.MediaRecorder);
    const speakBtn = $("#ivSpeak"), micBtn = $("#ivMic"), recBtn = $("#ivRec"), tip = $("#ivVoiceTip");
    if (!canSpeak) speakBtn.hidden = true;
    if (!SR) micBtn.hidden = true;
    if (!canRec) recBtn.hidden = true;
    tip.textContent = [
      canSpeak ? "考官朗读：系统语音读题干" : "",
      SR ? "语音作答：口头作答实时转文字" : "当前环境不支持语音听写，请用文字作答",
      canRec ? "录音回放：录音只在本页临时保存" : "",
    ].filter(Boolean).join("；");

    if (canSpeak) speakBtn.onclick = () => {
      if (window.speechSynthesis.speaking) {
        window.speechSynthesis.cancel();
        speakBtn.textContent = "考官朗读";
        return;
      }
      const u = new SpeechSynthesisUtterance(curQ.question);
      u.lang = "zh-CN"; u.rate = 0.95;
      u.onend = () => { speakBtn.textContent = "考官朗读"; };
      window.speechSynthesis.cancel();
      window.speechSynthesis.speak(u);
      speakBtn.textContent = "停止朗读";
    };

    if (SR) {
      let micOn = false;
      micBtn.onclick = () => {
        const ta = $("#ivA");
        if (micOn) { try { micH.stop(); } catch (e) {} return; }
        micH = new SR();
        micH.lang = "zh-CN";
        micH.continuous = true;
        micH.interimResults = true;
        let base = ta.value ? ta.value.replace(/\s*$/, "") + "，" : "";
        micH.onresult = e => {
          let finalTxt = "", interim = "";
          for (let i = e.resultIndex; i < e.results.length; i++) {
            const r = e.results[i];
            if (r.isFinal) finalTxt += r[0].transcript; else interim += r[0].transcript;
          }
          if (finalTxt) base += finalTxt;
          ta.value = base + interim;
        };
        micH.onerror = ev => {
          micOn = false; micBtn.textContent = "语音作答";
          const map = {
            "not-allowed": "麦克风权限被拒绝，请在系统设置里允许",
            "no-speech": "没有听到声音，请靠近麦克风再试",
            "network": "语音识别依赖联网服务，当前不可用，请改用文字作答",
          };
          toast(map[ev.error] || `语音识别失败：${ev.error}`);
        };
        micH.onend = () => { micOn = false; micBtn.textContent = "语音作答"; };
        try { micH.start(); } catch (e) { toast("语音识别启动失败，请改用文字作答"); return; }
        micOn = true; micBtn.textContent = "停止听写";
      };
    }

    if (canRec) {
      let recOn = false;
      recBtn.onclick = async () => {
        if (recOn) { try { recH.stop(); } catch (e) {} return; }
        try {
          recStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        } catch (e) {
          toast("无法开始录音：请检查麦克风权限");
          return;
        }
        const rec = new MediaRecorder(recStream);
        recH = rec;
        const chunks = [];
        rec.ondataavailable = ev => { if (ev.data && ev.data.size) chunks.push(ev.data); };
        rec.onstop = () => {
          recOn = false; recBtn.textContent = "录音回放";
          try { recStream.getTracks().forEach(t => t.stop()); } catch (e) {}
          recStream = null;
          if (recUrl) { try { URL.revokeObjectURL(recUrl); } catch (e) {} }
          recUrl = URL.createObjectURL(new Blob(chunks, { type: rec.mimeType || "audio/webm" }));
          const wrap = $("#ivAudioWrap");
          if (!wrap) return;
          wrap.style.display = "";
          wrap.innerHTML = `<audio controls src="${recUrl}" style="width:100%"></audio>
            <div class="muted" style="margin-top:4px">回放听语速与口头禅；录音只在本页临时保存</div>`;
        };
        rec.start();
        recOn = true; recBtn.textContent = "停止录音";
      };
    }
  }
  function drawLogs() {
    $("#ivLogs").innerHTML = logs.length ? logs.map(l => {
      const avg = Math.round(((l.content_score + l.logic_score + l.express_score) / 3) * 10) / 10;
      const color = avg >= 80 ? "var(--green)" : avg >= 60 ? "var(--amber)" : "var(--cinnabar)";
      return `<div class="gh-item" data-id="${l.id}">
        <span class="tag">${esc(l.category)}</span><b style="margin-left:6px;color:${color}">${avg}分</b>
        <span class="muted" style="font-size:calc(11.5px * var(--fs));margin-left:6px">内容 ${l.content_score}·逻辑 ${l.logic_score}·表达 ${l.express_score}</span>
        <span class="muted gh-date">${new Date(l.created_at * 1000).toLocaleDateString("zh-CN")}</span>
      </div>`;
    }).join("") : `<p class="muted">暂无练习记录</p>`;
    $$("#ivLogs .gh-item").forEach(el => el.onclick = async () => {
      const d = await api("/api/interview/log/" + el.dataset.id);
      $("#ivOut").innerHTML = `<div class="card g-detail">
        <p class="muted">历史点评 · ${new Date(d.created_at * 1000).toLocaleString("zh-CN")}</p>
        <div class="md-body">${md(d.comment)}</div></div>`;
      window.scrollTo({ top: $("#ivOut").offsetTop - 10, behavior: "smooth" });
    });
  }

  async function submit() {
    if (busy) return;
    const answer = $("#ivA").value.trim();
    if (!answer) { toast("请先写下作答"); return; }
    busy = true;
    stopTimer();
    const btn = $("#ivGo"); btn.disabled = true;
    $("#gTipIv").textContent = "点评中，约 30-60 秒…";
    $("#ivOut").innerHTML = `<div class="card g-detail"><div id="ivRes"></div></div>`;
    const box = $("#ivRes");
    let full = "", lastData = null;
    const answerMs = timerPhase.startsWith("作答") ? (answerTotal - Math.max(0, timerLeft)) * 1000 : 0;
    try {
      const r = await fetch("/api/interview/grade", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          qid: curQ ? curQ.id : 0, category: curQ ? curQ.category : curCat,
          question: curQ ? curQ.question : "", answer, answer_ms: answerMs,
        }),
      });
      if (!r.ok) throw new Error(await r.text());
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const frames = buf.split("\n\n");
        buf = frames.pop();
        for (const f of frames) {
          const line = f.split("\n").find(l => l.startsWith("data:"));
          if (!line) continue;
          const ev = JSON.parse(line.slice(5).trim());
          if (ev.type === "phase") $("#gTipIv").textContent = ev.text;
          else if (ev.type === "result") { lastData = ev.data; box.innerHTML = mIvResultHtml(ev.data); }
          else if (ev.type === "fallback") { full = ev.text; box.innerHTML = md(full); }
          else if (ev.type === "delta") { full += ev.text; box.innerHTML = md(full); }
          else if (ev.type === "error") { full += `\n\n⚠ ${ev.text}`; box.innerHTML = md(full); }
          else if (ev.type === "saved") {
            logs.unshift({
              id: +ev.text, category: curQ ? curQ.category : curCat, answer,
              content_score: lastData ? lastData.content : 0,
              logic_score: lastData ? lastData.logic : 0,
              express_score: lastData ? lastData.express : 0,
              created_at: Date.now() / 1000,
            });
            const st = await api("/api/interview/stats");
            Object.assign(stats, st);
            drawStats(); drawLogs();
          }
        }
      }
      $("#gTipIv").textContent = "点评完成，已存入记录";
    } catch (e) {
      box.innerHTML = md(full + `\n\n⚠ 请求失败：${esc(e.message)}`);
      $("#gTipIv").textContent = "点评失败，可重试";
    }
    busy = false; btn.disabled = false;
  }

  // ---------- 现场回应：多轮追问（EXAM-P2-001） ----------
  const SCEN = scens.items || [];
  const sessPost = async (url, body) => {
    const r = await fetch(url, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    if (!r.ok) throw new Error((await r.text()).slice(0, 160));
    return r.json();
  };
  const sessTitle = id => (SCEN.find(x => x.id === id) || {}).title || id;
  const ivTimer = { on: false, start: 0, tick: null };
  const tickClock = () => {
    const el = $("#ivSessClock");
    if (!el) return;
    if (!ivTimer.on) { el.textContent = "练习时长未开启"; return; }
    const sec = Math.max(0, Math.floor((Date.now() - ivTimer.start) / 1000));
    el.textContent = `练习时长 ${String(Math.floor(sec / 60)).padStart(2, "0")}:${String(sec % 60).padStart(2, "0")}`;
  };
  const setTimerOn = (on) => {
    ivTimer.on = !!on;
    if (ivTimer.tick) clearInterval(ivTimer.tick);
    ivTimer.tick = ivTimer.on ? setInterval(tickClock, 1000) : null;
    if (ivTimer.on) ivTimer.start = Date.now();
    tickClock();
  };
  const resetRoundTimer = () => { ivTimer.start = Date.now(); tickClock(); };
  const hintsBox = async (sid, extraHtml) => {
    try {
      const h = await api(`/api/interview/session/${encodeURIComponent(sid)}/hints`);
      const pre = (h.preset_followups || []).map(x => `<li>第 ${x.round_no} 轮：${esc(x.question)}</li>`).join("");
      const chk = (h.self_check || []).map(x => `<li>${esc(x)}</li>`).join("");
      return `${extraHtml || ""}<div style="margin-top:6px;padding:6px 8px;background:var(--paper);border-radius:8px;font-size:calc(12px * var(--fs))">
        <b>在线点评暂不可用，先按预置追问与自评清单自查</b>
        <div>预置追问：</div><ul style="margin:2px 0 0 16px">${pre}</ul>
        <div>自评清单：</div><ul style="margin:2px 0 0 16px">${chk}</ul>
        <div class="muted">${esc(h.note || "")}</div></div>`;
    } catch (e) {
      return extraHtml || "点评未返回内容，可按自评清单自评";
    }
  };
  const drawSessList = () => {
    const box = $("#ivSessList");
    if (!box) return;
    const active = sessList.filter(x => x.status === "active");
    box.innerHTML = sessList.length
      ? sessList.slice(0, 3).map(x =>
        `<span class="tag sess-open" data-sid="${esc(x.sid)}" style="margin-right:4px">${
          esc(sessTitle(x.scenario))} ${x.rounds_done}/${x.rounds_planned}</span>`).join("")
      : "还没有追问练习记录";
    $$("#ivSessList .sess-open").forEach(el => el.onclick = () => loadSess(el.dataset.sid));
    const rs = $("#ivSessResume");
    if (rs) {
      rs.hidden = !active.length;
      rs.dataset.sid = active.length ? active[0].sid : "";
    }
  };
  const drawSess = () => {
    const box = $("#ivSessBody");
    if (!box) return;
    if (!sessState) {
      box.innerHTML = `<p class="muted" style="font-size:calc(12.5px * var(--fs))">选角色与情境开练：每轮只问一个问题，结束后才给参考要点。</p>`;
      return;
    }
    const s = sessState, sc = s.scenario || {};
    const ans = (s.rounds || []).filter(r => r.kind === "answer");
    const retells = (s.rounds || []).filter(r => r.kind === "retell");
    const last = ans.filter(r => (r.answer || "").trim()).slice(-1)[0] || null;
    const rows = ans.map(r => `
      <div style="border-top:1px dashed var(--line);padding:6px 0;font-size:calc(12.5px * var(--fs))">
        <b>第 ${r.round_no + 1} 轮</b>${r.total_score != null ? ` · ${r.total_score} 分` : ""}
        <span class="muted">${r.question_source === "branch" ? "分支追问" : r.question_source === "general" ? "通用追问" : "首问"}${r.answer_ms ? ` · 用时 ${Math.round(r.answer_ms / 1000)} 秒` : ""}</span>
        <div style="margin-top:2px">${esc(r.question)}</div>
        ${r.trigger_reason ? `<div class="muted">依据：${esc(r.trigger_reason)}</div>` : ""}
        <div style="color:var(--ink-2)">${esc(r.answer || "（未作答）")}</div>
        ${(r.answer || "").trim() ? `<button class="btn btn-sm iv-grade" data-round="${r.round_no}" data-kind="answer" data-attempt="1" style="margin-top:4px">${r.grade_status === "graded" ? "重新点评" : "AI 点评"}</button>` : ""}
      </div>`).join("");
    const retellHtml = retells.map(r => `
      <div style="margin-top:6px;padding:6px 8px;background:var(--paper);border-left:3px solid var(--cinnabar);font-size:calc(12px * var(--fs))">
        重说 · 第 ${r.retell_of + 1} 轮${r.total_score != null ? ` · 修订表现 ${r.total_score} 分` : ""}<br>原句：${esc((r.change || {}).before || "")}<br>改后：${esc((r.change || {}).after || "")}
        <div><button class="btn btn-sm iv-grade" data-round="${r.round_no}" data-kind="retell" data-attempt="${r.attempt || 1}" style="margin-top:4px">${r.grade_status === "graded" ? "重新点评重说" : "点评重说"}</button></div>
      </div>`).join("");
    const cur = s.current;
    const curHtml = cur ? `
      <div style="margin-top:8px;padding:8px 10px;background:var(--paper);border-radius:8px">
        <div class="muted" style="font-size:calc(12px * var(--fs))">第 ${cur.round_no + 1} 轮</div>
        <div id="ivSessQ" style="line-height:1.75;margin-top:2px">${esc(cur.question)}</div>
        ${(cur.disclosed || []).length ? `<div class="muted" style="font-size:calc(12px * var(--fs))">已知事实：${cur.disclosed.map(esc).join("；")}</div>` : ""}
        <textarea id="ivSessA" rows="5" placeholder="先说做什么，再说需要谁配合、怎么反馈" style="margin-top:6px"></textarea>
        <button class="btn btn-primary btn-block" id="ivSessGo" style="margin-top:6px">提交本轮</button>
        <div style="display:flex;gap:6px;margin-top:6px">
          <button class="btn btn-sm" id="ivSessGrade" style="flex:1"${last ? "" : " hidden"}>AI 点评上一轮</button>
          <button class="btn btn-sm" id="ivSessFinish" style="flex:1">提前结束</button>
        </div>
      </div>` : "";
    const retellBox = last ? `
      <div style="margin-top:8px">
        <div class="muted" style="font-size:calc(12px * var(--fs))">重说一句（不覆盖原答，只列修订对照）</div>
        <textarea id="ivSessRetell" rows="3" placeholder="把含糊的承诺改成可跟进的动作" style="margin-top:4px"></textarea>
        <button class="btn btn-sm" id="ivSessRetellGo" style="margin-top:4px">保存重说</button>
      </div>` : "";
    const rep = s.report;
    const repRetells = ((rep && rep.retells) || []).map(x => `
      <li>第 ${x.round_no + 1} 轮重说${x.graded ? `：${x.total} 分` : "：未点评"}</li>`).join("");
    const repHtml = rep ? `
      <div style="margin-top:10px;border-left:3px solid var(--indigo);padding-left:9px;font-size:calc(12.5px * var(--fs))">
        <b>参考要点</b> · ${rep.rounds_done}/${rep.rounds_planned} 轮${
          rep.scores && rep.scores.avg_total != null ? ` · 均分 ${rep.scores.avg_total}` : " · 暂无有效评分"}
        <div style="margin-top:3px;line-height:1.75">${esc(rep.reference)}</div>
        <div style="margin-top:4px"><b>自评清单</b></div>
        <ul style="margin:2px 0 0 16px">${rep.self_check.map(x => `<li>${esc(x)}</li>`).join("")}</ul>
        ${repRetells ? `<div style="margin-top:4px"><b>修订表现</b><ul style="margin:2px 0 0 16px">${repRetells}</ul></div>` : ""}
      </div>` : "";
    box.innerHTML = `
      <div class="muted" style="margin-top:8px;font-size:calc(12px * var(--fs))">${esc(sc.role || "")} · ${esc(sc.title || "")} · ${s.answered}/${s.session.rounds_planned} 轮${
        s.session.status === "finished" ? " · 已结束" : ""}</div>
      ${rows}${retellHtml}${curHtml}${retellBox}${repHtml}
      <div id="ivSessOut" style="margin-top:6px"></div>`;
    const go = $("#ivSessGo");
    if (go) go.onclick = submitRound;
    const gd = $("#ivSessGrade");
    if (gd) gd.onclick = () => gradeRound(last ? last.round_no : 0, "answer", 1);
    const fin = $("#ivSessFinish");
    if (fin) fin.onclick = finishSess;
    const rg = $("#ivSessRetellGo");
    if (rg) rg.onclick = () => retellRound(last ? last.round_no : 0);
    $$("#ivSessBody .iv-grade").forEach(el => el.onclick = () =>
      gradeRound(Number(el.dataset.round), el.dataset.kind, Number(el.dataset.attempt || 1)));
  };
  const loadSess = async (sid) => {
    try {
      sessState = await api("/api/interview/session/" + encodeURIComponent(sid));
      resetRoundTimer();
      drawSess();
      sessList = (await api("/api/interview/sessions")).items || sessList;
      drawSessList();
    } catch (e) { toast("会话加载失败：" + e.message); }
  };
  async function submitRound() {
    if (!sessState || !sessState.current) return;
    const ta = $("#ivSessA");
    const text = ta ? ta.value.trim() : "";
    if (!text) { toast("请先写下本轮回应"); return; }
    try {
      sessState = await sessPost(`/api/interview/session/${sessState.session.sid}/answer`, {
        round_no: sessState.current.round_no, answer: text, submit_key: `m${Date.now()}`,
        think_ms: 0,
        answer_ms: ivTimer.on ? Math.max(0, Date.now() - ivTimer.start) : 0,
      });
      resetRoundTimer();
      drawSess();
      sessList = (await api("/api/interview/sessions")).items || sessList;
      drawSessList();
    } catch (e) { toast("提交失败：" + e.message); }
  }
  async function gradeRound(roundNo, kind, attempt) {
    if (!sessState) return;
    const kd = kind || "answer", att = attempt || 1;
    const r = (sessState.rounds || []).find(x => x.kind === kd && x.round_no === roundNo && (x.attempt || 1) === att);
    if (!r || !(r.answer || "").trim()) return;
    const sid = sessState.session.sid;
    const out = $("#ivSessOut");
    if (out) out.innerHTML = `<div class="muted">正在点评…</div>`;
    let full = "", lastData = null, failed = "";
    try {
      const resp = await fetch("/api/interview/grade", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          category: sessState.session.category, question: r.question, answer: r.answer,
          sid, round_no: roundNo, kind: kd, attempt: att,
        }),
      });
      if (!resp.ok) throw new Error((await resp.text()).slice(0, 160));
      const reader = resp.body.getReader(), dec = new TextDecoder();
      let buf = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const frames = buf.split("\n\n");
        buf = frames.pop();
        for (const f of frames) {
          const line = f.split("\n").find(l => l.startsWith("data:"));
          if (!line) continue;
          const ev = JSON.parse(line.slice(5).trim());
          if (ev.type === "result") { lastData = ev.data; if (out) out.innerHTML = ivResultHtml(ev.data); }
          else if (ev.type === "fallback") { full = ev.text; if (out) out.innerHTML = md(full); }
          else if (ev.type === "error") { failed = ev.text; full += `\n\n⚠ ${ev.text}`; if (out) out.innerHTML = md(full); }
        }
      }
      if (lastData) {
        sessState = await api("/api/interview/session/" + encodeURIComponent(sid));
        drawSess();
        const o2 = $("#ivSessOut");
        if (o2) o2.innerHTML = ivResultHtml(lastData);
        sessList = (await api("/api/interview/sessions")).items || sessList;
        drawSessList();
      } else {
        const degrade = await hintsBox(sid, `${md(full)}<div class="muted">点评未完成${failed ? "：" + esc(failed) : ""}，原答已保留，可稍后补评。</div>`);
        const o2 = $("#ivSessOut");
        if (o2) o2.innerHTML = degrade;
      }
    } catch (e) {
      const degrade = await hintsBox(sid, `${md(full)}<div class="muted">⚠ 点评失败：${esc(e.message)}。原答已保留，恢复网络后可补评。</div>`);
      const o2 = $("#ivSessOut");
      if (o2) o2.innerHTML = degrade;
    }
  }
  async function retellRound(roundNo) {
    const ta = $("#ivSessRetell");
    const text = ta ? ta.value.trim() : "";
    if (!text) { toast("请先写下重说内容"); return; }
    try {
      sessState = await sessPost(`/api/interview/session/${sessState.session.sid}/retell`, {
        round_no: roundNo, answer: text, submit_key: `mr${Date.now()}`,
      });
      drawSess();
    } catch (e) { toast("重说保存失败：" + e.message); }
  }
  async function finishSess() {
    if (!sessState) return;
    try {
      sessState = await sessPost(`/api/interview/session/${sessState.session.sid}/finish`, {});
      drawSess();
      sessList = (await api("/api/interview/sessions")).items || sessList;
      drawSessList();
    } catch (e) { toast("结束失败：" + e.message); }
  }
  const initSess = () => {
    if (!$("#ivScen")) return;
    $("#ivScen").innerHTML = SCEN.length
      ? SCEN.map(s => `<option value="${s.id}">${esc(s.role)} · ${esc(s.title)}</option>`).join("")
      : `<option value="">暂无情境</option>`;
    $("#ivSessStart").onclick = async () => {
      const id = $("#ivScen").value;
      if (!id) return;
      try {
        sessState = await sessPost("/api/interview/session", { scenario: id });
        resetRoundTimer();
        drawSess();
        sessList = (await api("/api/interview/sessions")).items || sessList;
        drawSessList();
      } catch (e) { toast("开始失败：" + e.message); }
    };
    $("#ivSessResume").onclick = () => {
      const sid = $("#ivSessResume").dataset.sid;
      if (sid) loadSess(sid);
    };
    const tchk = $("#ivTimerChk");
    if (tchk) tchk.onchange = () => setTimerOn(tchk.checked);
    drawSessList(); drawSess();
  };
  initSess();

  drawStats(); drawLogs();
  // 无题目时上面渲染的是空状态，选题相关元素不存在，绑定要跳过（建议7）
  if (!noQ) {
    drawCats(); drawSel(); drawQ();
    $("#ivSel").onchange = () => {
      curQ = (qdata.items.find(q => String(q.id) === $("#ivSel").value)) || null;
      stopTimer(); drawQ();
    };
    $("#ivStart").onclick = () => { stopTimer(); drawQ(); startTimer(qdata.think_seconds, "思考"); };
  }
}

/* ---------- 能力雷达 & 学习计划（2.1） ---------- */

function mRadarSvg(items) {
  const R = 88;                                   // 雷达半径（用户单位）
  const n = items.length || 1;
  const ang = i => -Math.PI / 2 + i * 2 * Math.PI / n;
  // 以原点为圆心算几何，最后按「所有元素 + 标签」的包围盒反推 viewBox。
  // 固定 viewBox（原先 0 0 260 260）在模块名较长或小屏（<360px）时会把最外侧
  // 标签裁掉，这里改成算出来的，从根上避免裁切。
  const pt = (i, r) => [Math.cos(ang(i)) * R * r, Math.sin(ang(i)) * R * r];
  const rings = [0.25, 0.5, 0.75, 1].map(r =>
    `<polygon points="${items.map((_, i) => pt(i, r).map(v => v.toFixed(1)).join(",")).join(" ")}"
      fill="none" stroke="var(--line)" stroke-width="1"/>`).join("");
  const axes = items.map((_, i) => {
    const p = pt(i, 1);
    return `<line x1="0" y1="0" x2="${p[0].toFixed(1)}" y2="${p[1].toFixed(1)}" stroke="var(--line-soft)" stroke-width="1"/>`;
  }).join("");
  const vals = items.map(it => (it.rate === null || it.rate === undefined) ? 0.05 : Math.max(0.05, it.rate));
  const poly = items.map((_, i) => pt(i, vals[i]).map(v => v.toFixed(1)).join(",")).join(" ");
  const dots = items.map((_, i) => {
    const p = pt(i, vals[i]);
    return `<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="2.6" fill="var(--cinnabar)"/>`;
  }).join("");

  const FS = 11, PFS = 10, PAD = 6;               // 模块名字号 / 百分比字号 / 内边距
  const boxes = [[-R, -R, R, R]];                 // 雷达本体先入包围盒
  const labels = items.map((it, i) => {
    const p = pt(i, 1.22);
    const name = esc(it.module);
    const anchor = Math.abs(p[0]) < 8 ? "middle" : (p[0] > 0 ? "start" : "end");
    const pct = (it.rate === null || it.rate === undefined) ? "未练" : Math.round(it.rate * 100) + "%";
    // 中文按 1em/字估算（偏保守），避免标签算出界
    const w = Math.max(name.length * FS, pct.length * FS * 0.6);
    const x0 = anchor === "start" ? p[0] : anchor === "end" ? p[0] - w : p[0] - w / 2;
    boxes.push([x0, p[1] - FS, x0 + w, p[1] + 15]);
    return `<text x="${p[0].toFixed(1)}" y="${(p[1] + 2).toFixed(1)}" text-anchor="${anchor}" font-size="${FS}" fill="var(--ink-2)">${name}</text>
      <text x="${p[0].toFixed(1)}" y="${(p[1] + 13).toFixed(1)}" text-anchor="${anchor}" font-size="${PFS}" fill="var(--ink-3)">${pct}</text>`;
  }).join("");

  const minX = Math.floor(Math.min(...boxes.map(b => b[0])) - PAD);
  const minY = Math.floor(Math.min(...boxes.map(b => b[1])) - PAD);
  const W = Math.ceil(Math.max(...boxes.map(b => b[2])) + PAD - minX);
  const H = Math.ceil(Math.max(...boxes.map(b => b[3])) + PAD - minY);
  return `<svg viewBox="${minX} ${minY} ${W} ${H}" width="100%"
    style="max-width:${W}px;display:block;margin:0 auto" role="img" aria-label="能力雷达">
    ${rings}${axes}
    <polygon points="${poly}" fill="rgba(140,43,33,.16)" stroke="var(--cinnabar)" stroke-width="2"/>
    ${dots}${labels}</svg>`;
}

const M_PLAN_TG = { guokao: "国考", neimenggu: "内蒙古", shiye_c: "事业单位C类", other: "拓展联考" };

async function renderPlan() {
  const rad = (await api("/api/ability/radar")).items;
  const plan = await api("/api/study-plan");
  let items = plan.items || [], todayStr = plan.today || "";
  let summary = plan.summary || { total: 0, done: 0, rate: 0 };
  const examDate = plan.exam_date || "";   // N3：预填已保存的考试日期
  const tgCfg = plan.targets || { primary: "", secondary: "", active: [], dates: {} };
  const activeTargets = (tgCfg.active && tgCfg.active.length) ? tgCfg.active : [];
  const tgLabel = t => M_PLAN_TG[t] || t || "未归属";
  let lastDays = [];
  let lastConflicts = plan.conflicts || [];
  let lastArchived = plan.archived || [];
  // N2：把今日计划完成度同步给提醒（planOnly 时据此决定要不要打扰）
  syncPlanState(todayStr, summary.done, summary.total);
  syncWidget(examDate, summary.done, summary.total);   // G8：同步给桌面小组件

  const mDateInputs = activeTargets.length ? activeTargets.map(t => `
    <label class="g-total" style="display:block;margin-bottom:8px">${esc(tgLabel(t))}考试日期
      <input type="date" id="plDate_${esc(t)}" value="${esc((tgCfg.dates || {})[t] || "")}" style="width:auto"/></label>`).join("")
    : `<label class="g-total" style="display:block;margin-bottom:8px">考试日期
      <input type="date" id="plExam" value="${esc(examDate)}" style="width:auto"/></label>`;

  view.innerHTML = `
    <div class="page-head">
      <h2>能力雷达 & 学习计划</h2>
      <p class="muted">五模块 + 综应一图看水平；双考日程按每日分钟预算排期</p>
    </div>
    <div class="card">
      <h3 class="sec">能力雷达</h3>
      ${mRadarSvg(rad)}
      <div class="muted" style="font-size:calc(12px * var(--fs));line-height:1.9;margin-top:6px">
        ${rad.map(r => {
          const c = r.level === "弱" ? "var(--cinnabar)" : r.level === "强" ? "var(--green)" : r.level === "未练" ? "var(--ink-3)" : "var(--amber)";
          return `<span style="display:inline-block;min-width:104px">${esc(r.module)}：<b style="color:${c}">${r.level}</b>${r.n ? `（${r.n}）` : ""}</span>`;
        }).join("")}
      </div>
    </div>
    <div class="card">
      <h3 class="sec">生成 / 更新计划</h3>
      ${mDateInputs}
      <div style="display:flex;gap:10px;margin-bottom:10px;flex-wrap:wrap">
        <label class="g-total">每日分钟 <input type="number" id="plMinutes" value="${plan.daily_minutes || 45}" min="5" max="600" style="width:64px"/></label>
        <label class="g-total">主攻:第二 <input type="text" id="plRatio" value="${(plan.ratio || [2, 1]).join(":")}" style="width:52px"/></label>
        <label class="g-total">天数 <input type="number" id="plDays" value="14" min="1" max="60" style="width:64px"/></label>
        <label class="g-total">每日题量 <input type="number" id="plDaily" value="30" min="10" max="200" step="5" style="width:72px"/></label>
      </div>
      <button class="btn btn-primary btn-block" id="plGen">生成计划</button>
      <p class="muted" style="font-size:calc(12px * var(--fs));line-height:1.8;margin-top:8px">
        每日分钟先扣到期复习与共通复测，剩余按主攻∶第二目标（默认 2∶1）分配；目标内按年度模板占比 × 弱项系数归一化，政治理论独立模块。
      </p>
      <div id="plStat" class="muted" style="font-size:calc(12.5px * var(--fs));margin-top:8px">
        当前计划：共 <b>${summary.total}</b> 题 · 已完成 <b>${summary.done}</b> 题（${Math.round((summary.rate || 0) * 100)}%）
      </div>
      <div id="plNotice" class="muted" style="font-size:calc(12px * var(--fs));margin-top:6px;color:var(--amber)"></div>
    </div>
    <div class="card">
      <h3 class="sec">计划表</h3>
      <div id="planBody"></div>
    </div>`;

  function drawStat() {
    $("#plStat").innerHTML = `当前计划：共 <b>${summary.total}</b> 题 · 已完成 <b>${summary.done}</b> 题（${Math.round((summary.rate || 0) * 100)}%）`;
  }
  function drawNotice() {
    const parts = [];
    lastArchived.forEach(a => parts.push(`已归档 ${tgLabel(a.target)}：${a.reason || "考试日期已过"}`));
    lastConflicts.forEach(c => parts.push(c.message || "两考模考时段冲突"));
    const daySum = lastDays.find(d => d.day === todayStr);
    if (daySum && daySum.coverage) {
      const cov = daySum.coverage;
      const labels = Object.keys(cov).filter(k => k !== "total")
        .map(k => `${tgLabel(k)} ${cov[k]} 分钟`).join(" · ");
      parts.push(`今日预算 ${daySum.budget} 分钟：共通 ${daySum.common_minutes} 分钟 · ${labels}`);
    }
    $("#plNotice").textContent = parts.join("；");
  }
  function draw() {
    const byDay = {};
    items.forEach(it => (byDay[it.day] = byDay[it.day] || []).push(it));
    const days = Object.keys(byDay).sort();
    $("#planBody").innerHTML = days.length ? days.map(day => {
      const list = byDay[day];
      const tot = list.reduce((a, b) => a + (b.minutes || b.n || 0), 0);
      const dn = list.filter(x => x.done).reduce((a, b) => a + (b.minutes || b.n || 0), 0);
      const all = list.every(x => x.done);
      const sum = lastDays.find(d => d.day === day);
      const cov = sum && sum.coverage ? Object.keys(sum.coverage).filter(k => k !== "total")
        .map(k => `${tgLabel(k)} ${sum.coverage[k]}分`).join(" · ") : "";
      return `<div class="pl-day ${day === todayStr ? "today" : ""}">
        <div class="pl-day-head"><b>${day}${day === todayStr ? " · 今天" : ""}</b>
          <span class="pl-prog">${sum ? `预算 ${sum.budget} 分 · ` : ""}${dn}/${tot} ${all ? "✅" : ""}${cov ? ` · 覆盖 ${cov}` : ""}</span></div>
        ${list.map(it => {
          const tgTxt = it.common ? "共通" : (it.targets || []).map(tgLabel).join("+") || "";
          return `
          <label class="pl-item ${it.done ? "done" : ""}">
            <input type="checkbox" data-task="${esc(it.task_id || "")}" data-day="${day}" data-module="${esc(it.module)}" ${it.done ? "checked" : ""}/>
            <span class="pl-mod">${esc(it.module)}</span>
            ${tgTxt ? `<span class="tag">${esc(tgTxt)}</span>` : ""}
            <span class="pl-n">${it.minutes ? it.minutes + "分" : it.n + "题"}</span>
            ${it.locked ? `<span class="pl-kd">已锁定</span>` : ""}
            ${it.module === "模考" ? `<span class="pl-kd">全真模考</span>` : (it.kaodian ? `<span class="pl-kd">${esc(it.kaodian)}</span>` : `<span class="pl-kd"></span>`)}
            ${it.module === "模考" || it.kind === "essay" ? "" : `<a class="pl-go" href="#/paper/${encodeURIComponent(it.module)}">去练</a>`}
          </label>`;
        }).join("")}
      </div>`;
    }).join("") : `<p class="muted">还没有计划，点上方「生成计划」</p>`;
    $$("#planBody .pl-item input").forEach(cb => cb.onchange = async () => {
      const it = items.find(x => (cb.dataset.task && x.task_id === cb.dataset.task)
        || (!cb.dataset.task && x.day === cb.dataset.day && x.module === cb.dataset.module));
      if (it) it.done = cb.checked ? 1 : 0;
      const payload = { day: cb.dataset.day, module: cb.dataset.module, done: cb.checked };
      if (cb.dataset.task) payload.task_id = cb.dataset.task;
      const r = await api("/api/study-plan/toggle", payload);
      if (r && r.code === "ambiguous") {
        const names = (r.choices || []).map(c => `${(c.targets || []).map(tgLabel).join("+") || "共通"}#${c.task_id}`).join("、");
        toast("同日同名任务有多项：" + names);
      }
      if (r && r.summary) { summary = r.summary; drawStat(); }
      draw();
      syncPlanState(todayStr, summary.done, summary.total);   // N2：完成度变化即时同步
      syncWidget(($("#plExam") && $("#plExam").value) || examDate, summary.done, summary.total);   // G8
    });
  }
  draw();
  drawNotice();

  $("#plGen").onclick = async () => {
    const btn = $("#plGen"); btn.disabled = true; btn.textContent = "生成中…";
    try {
      const ratio = ($("#plRatio").value || "2:1").split(/[:：/]/).map(x => +x || 0);
      const payload = {
        days: +$("#plDays").value || 14,
        daily_n: +$("#plDaily").value || 30,
        daily_minutes: +$("#plMinutes").value || 45,
        ratio: ratio.length >= 2 ? ratio : [2, 1],
      };
      if (activeTargets.length) {
        const dates = {};
        activeTargets.forEach(t => {
          const el = document.getElementById("plDate_" + t);
          if (el) dates[t] = el.value || "";
        });
        payload.exam_dates = dates;
      } else {
        payload.exam_date = ($("#plExam") && $("#plExam").value) || "";
      }
      const r = await api("/api/study-plan/generate", payload);
      items = r.items || [];
      if (r.summary) summary = r.summary;
      lastDays = r.days || [];
      lastConflicts = r.conflicts || [];
      lastArchived = r.archived || [];
      drawStat(); draw(); drawNotice();
      syncPlanState(todayStr, summary.done, summary.total);   // N2：新计划即刻同步
      syncWidget(examDate, summary.done, summary.total);   // G8
      toast("✅ 计划已生成");
    } catch (e) { toast("生成失败：" + e.message); }
    btn.disabled = false; btn.textContent = "生成计划";
  };
}

const ROUTES = {
  training: renderTrainingCenter, "review-center": renderReviewCenter, knowledge: () => renderMobileCenter("knowledge"), reports: () => renderMobileCenter("reports"), manage: () => renderMobileCenter("manage"), summary: renderLearningSummary,
  home: renderHome, practice: renderPractice, review: renderReview, me: renderMe,
  login: renderLogin, register: renderRegister,
  all: renderAll, report: renderReport,
  time: renderTimeAnalysis,
  speed: renderSpeed, wordfill: renderWordfill,
  essay: renderEssay, topics: renderTopics, wenxian: renderWenxian,
  "zy-notes": renderZyNotes,
  "xc-notes": renderXcNotes,
  "sl-notes": renderSlNotes,
  kb: renderKb,
  argument: renderArgument, "argument-quiz": renderArgumentQuiz,
  "ai-ask": renderAiAsk,
  shizheng: renderShizheng, grade: renderGrade,
  cards: renderCards,
  search: renderSearch, doubts: renderDoubts,
  notes: renderNotes,
  mydocs: renderMyDocs,
  mastery: renderMastery,
  plan: renderPlan,
  interview: renderInterview,
  guide: renderGuide,
  help: renderHelp,
  share: renderShare,
  import: renderImport, settings: renderSettings,
  history: renderHistory,
};
TODO_ROUTES.forEach(r => {
  const label = HUB.flatMap(g => g.items).find(i => i[0] === r)?.[2] || r;
  ROUTES[r] = makeTodo(label);
});

/* ---------- 首页 ---------- */

function todayStr() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

/* U-2 每日开门状态：null=尚未从服务器确认，true/false */
let DAILY_DONE = null;

/* UX-02 首次使用与配置状态（移动端）：题库为空 / AI 未配置时给出说明与直达入口。
   只用已有数据（stats.doc_counts + /api/settings），可关闭（当天不再提示，走本地 Pref）。 */
function setupCard(s, cfg) {
  if (Pref.get("setup_hide", "") === todayStr()) return "";
  const docs = Object.values(s.doc_counts || {}).reduce((a, b) => a + b, 0);
  const aiReady = !!(cfg && cfg.deepseek_api_key);
  const graded = s.answers_graded ?? s.answers_total ?? 0;
  if (docs > 0 && graded > 0 && aiReady) return "";
  const canPractice = docs > 0;
  const steps = [
    { n: 1, done: docs > 0, title: "题库",
      desc: docs > 0 ? `已就绪（${docs} 篇）` : "示例库已垫底，也可以导入自己的题源。",
      href: docs > 0 ? "#/search" : "#/import", label: docs > 0 ? "查看题库" : "去导入" },
    { n: 2, done: graded > 0, title: "第一组练习",
      desc: graded > 0 ? `已判分 ${graded} 次，继续保持。` : "先做 10 题，不用先配 AI。",
      href: canPractice ? "#/paper" : "#/import", label: graded > 0 ? "继续练习" : canPractice ? "开始练习" : "先导入" },
    { n: 3, done: aiReady, title: "复盘与 AI（可选）",
      desc: aiReady ? "AI 已配置，可以去看学习报告。" : "AI 答疑/批改需要 DeepSeek Key；不配置也能刷题。",
      href: aiReady ? "#/reports" : "#/settings", label: aiReady ? "看报告" : "去配置" },
  ];
  return `<div class="card setup-card" id="setupCard">
    <div class="setup-head"><b>开始使用 · 3 步</b>
      <button class="setup-x" id="setupX" type="button" aria-label="关闭提示">${UiIcon.svg("close", 14)}</button></div>
    ${steps.map(it => `<div class="setup-item">
      <span class="setup-ico" aria-hidden="true">${it.done ? "✓" : it.n}</span>
      <div class="setup-tx"><b>${esc(it.title)}${it.done ? " · 已完成" : ""}</b><p>${esc(it.desc)}</p></div>
      <a class="btn btn-sm btn-primary" href="${it.href}">${esc(it.label)}</a>
    </div>`).join("")}
  </div>`;
}

/* ---------- 新手引导：首次分步蒙层 + 可随时重看 ---------- */

const GUIDE_STEPS = [
  { sel: "", title: "欢迎使用上岸自习室",
    desc: "三步就能上手：选一个入口开始 → 做完及时复盘 → 每周看一次数据。后面的几步会带你认一下刷题、速查、笔记与每日目标。这个引导只出现一次，之后可在「使用指南」重看。" },
  { sel: "#recGo", title: "从今日推荐开始",
    desc: "不知道先做什么，就点这里。系统按掌握度组 15 题，弱项优先。" },
  { sel: "#entryPractice", title: "刷题 · 组卷与专项训练",
    desc: "整卷模拟或按模块专项练；每题下方可以写笔记，写过的会汇总到「我的笔记」。" },
  { sel: "#entryReview", title: "错题与到期复习",
    desc: "做完题先来这里。答错的题会自动进错题本，到期复习也会排好。" },
  { sel: "#entryAi", title: "卡住了就问 AI",
    desc: "没思路、看不懂解析都可以直接问；也支持上传题目图片。" },
  { sel: "#entryCards", title: "辨析卡记忆",
    desc: "易混词、易错点做成卡片，按到期提醒翻看，每天顺手过几张。" },
  { sel: "#tabbar a[data-tab='knowledge']", title: "速查与知识资料",
    desc: "在「资料」里：行测/申论速查各分六个模块，点大框进入该模块，再点一次回到入口页；还有知识点综合与全文搜索。" },
  { sel: "#dataCard", title: "学习数据与目标",
    desc: "展开明细可看正确率、连续学习与称号进度；首页上方的「今日学习目标」显示题量与专注完成度。随时点「使用指南」可重看这轮引导。" },
];

let guideState = null;

function closeGuide(mark) {
  const mask = document.querySelector(".guide-mask");
  if (!mask) return;
  if (guideState) {
    window.removeEventListener("resize", guideState.reposition);
    window.removeEventListener("scroll", guideState.reposition, true);
  }
  guideState = null;
  mask.remove();
  document.body.style.overflow = "";
  if (mark) Pref.set("onboard_done", true);
}

function openGuide() {
  if (document.querySelector(".guide-mask")) return;
  const steps = GUIDE_STEPS.filter(st => !st.sel || document.querySelector(st.sel));
  if (!steps.length) return;
  let i = 0;
  const mask = document.createElement("div");
  mask.className = "guide-mask";
  mask.innerHTML = `
    <div class="guide-spot" id="gSpot" aria-hidden="true"></div>
    <div class="guide-tip" id="gTip" role="dialog" aria-modal="true" aria-labelledby="gTitle">
      <div class="guide-count" id="gStep"></div>
      <h3 id="gTitle"></h3>
      <p id="gDesc"></p>
      <div class="guide-actions">
        <button class="btn btn-ghost btn-sm" id="gSkip" type="button">跳过</button>
        <button class="btn btn-sm" id="gPrev" type="button">上一步</button>
        <button class="btn btn-primary btn-sm" id="gNext" type="button">下一步</button>
      </div>
    </div>`;
  document.body.appendChild(mask);
  document.body.style.overflow = "hidden";
  const tip = $("#gTip", mask), spot = $("#gSpot", mask);

  /* 只更新高亮位置：滚动/旋转时调用，绝不再次 scrollIntoView，避免抖动 */
  function geometry() {
    const st = steps[i];
    const el = st.sel ? document.querySelector(st.sel) : null;
    if (!el) {
      mask.classList.add("dim");
      spot.style.display = "none";
      tip.classList.add("center");
      tip.style.top = "";
      return;
    }
    mask.classList.remove("dim");
    tip.classList.remove("center");
    const r = el.getBoundingClientRect(), pad = 5;
    spot.style.display = "block";
    spot.style.top = `${Math.max(6, r.top - pad)}px`;
    spot.style.left = `${Math.max(6, r.left - pad)}px`;
    spot.style.width = `${Math.min(window.innerWidth - 12, r.width + pad * 2)}px`;
    spot.style.height = `${r.height + pad * 2}px`;
    const tipH = tip.offsetHeight || 180;
    let top = r.bottom + 12;
    if (top + tipH > window.innerHeight - 16) top = Math.max(16, r.top - tipH - 12);
    tip.style.top = `${top}px`;
  }

  function show(n, scroll) {
    i = Math.max(0, Math.min(steps.length - 1, n));
    const st = steps[i];
    $("#gStep").textContent = `${i + 1} / ${steps.length}`;
    $("#gTitle").textContent = st.title;
    $("#gDesc").textContent = st.desc;
    $("#gPrev").disabled = i === 0;
    $("#gNext").textContent = i === steps.length - 1 ? "完成" : "下一步";
    const el = st.sel ? document.querySelector(st.sel) : null;
    if (el && scroll) {
      try { el.scrollIntoView({ block: "center", behavior: "smooth" }); }
      catch (e) { el.scrollIntoView(); }
    }
    if (scroll) setTimeout(geometry, 300);
    else geometry();
  }

  $("#gPrev", mask).onclick = () => show(i - 1, true);
  $("#gNext", mask).onclick = () => {
    if (i >= steps.length - 1) closeGuide(true);
    else show(i + 1, true);
  };
  $("#gSkip", mask).onclick = () => closeGuide(true);
  mask.addEventListener("click", e => { if (e.target === mask) closeGuide(true); });
  function onKey(e) {
    if (!document.querySelector(".guide-mask")) {
      document.removeEventListener("keydown", onKey);
      return;
    }
    if (e.key === "Escape") closeGuide(true);
    else if (e.key === "ArrowRight") { if (i >= steps.length - 1) closeGuide(true); else show(i + 1, true); }
    else if (e.key === "ArrowLeft") show(i - 1, true);
  }
  document.addEventListener("keydown", onKey);
  guideState = { reposition: geometry };
  window.addEventListener("resize", geometry);
  window.addEventListener("scroll", geometry, true);
  show(0, false);
  setTimeout(() => { const b = $("#gNext", mask); if (b) b.focus(); }, 50);
}

/* 首次进首页自动播放；从「使用指南」点重播则走 guide_replay 标记 */
function maybeOnboard() {
  if (Pref.get("guide_replay", false)) {
    Pref.set("guide_replay", false);
    setTimeout(() => openGuide(), 500);
    return;
  }
  if (Pref.get("onboard_done", false)) return;
  setTimeout(() => {
    if ((location.hash || "#/home") !== "#/home") return;
    if (!document.querySelector(".guide-mask")) openGuide();
  }, 800);
}

async function renderLearningSummary() {
  const seq = routeSeq;
  const [s, pl, drafts, cfg, tgt] = await Promise.all([
    api("/api/stats"), api("/api/study-plan"), DraftPaper.list(),
    api("/api/settings").catch(() => null),   // UX-02：读 AI 配置状态；失败不影响首页
    api("/api/exam-targets").catch(() => null)]);   // EXAM-P0：当前备考目标
  if (!routeAlive(seq)) return null;   // 已切走：丢弃迟到的首页渲染
  const targetCatalog = tgt && tgt.catalog;
  const targetCurrent = tgt && tgt.current;
  window.__mExamTargets = { catalog: targetCatalog, current: targetCurrent };
  const targetHtml = targetCatalog
    ? `<div id="mHomeTarget">${ExamTarget.barHtml(targetCatalog, targetCurrent, { mobile: true })}</div>`
    : "";
  const todayGraded = s.today_graded ?? s.today_answers;
  const rate = todayGraded ? Math.round(s.today_correct / todayGraded * 100) : 0;
  const totalGraded = s.answers_graded ?? s.answers_total;
  const totalRate = totalGraded ? Math.round(s.answers_correct / totalGraded * 100) : 0;
  const rank = gameRank(totalGraded);
  let nextAt = 0;
  for (const [k] of RANKS) if (k > totalGraded) { nextAt = k; break; }
  const rankPct = nextAt
    ? Math.min(100, Math.round(totalGraded / nextAt * 100)) : 100;
  DAILY_DONE = s.today_answers > 0 || Pref.get("dskip", "") === todayStr();
  const primaryAction = homePrimaryAction({ drafts, stats: s });
  // N2：首页也同步一次今日计划完成度（保证提醒判断不过期）
  if (pl && pl.summary) syncPlanState(pl.today, pl.summary.done, pl.summary.total);
  // G8：首页是最常打开的页，顺便把「考试日期 + 今日完成度」推给桌面小组件
  syncWidget(s.exam_date, pl && pl.summary ? pl.summary.done : 0,
    pl && pl.summary ? pl.summary.total : 0);
  const focusMin = Math.round((s.today_focus || 0) / 60);
  view.innerHTML = `
    ${targetHtml}
    ${homeCtaHtml(primaryAction, "card")}
    ${setupCard(s, cfg)}
    ${countdownBanner(s.exam_date, s.days_left)}
    ${draftCardHtml(drafts)}

    ${DAILY_DONE ? "" : `
    <div class="card daily-door" id="dailyCard">
      <div class="door-title">${UiIcon.html("calendar", 14)}每日一题 · 可选热身</div>
      <div class="muted">做完热身题更快进入状态；也可以跳过，直接去练习、复习或资料页。</div>
      <button class="btn btn-primary btn-block" id="dailyGo" style="margin-top:10px">抽今日一题</button>
      <button class="btn btn-ghost btn-block" id="dailySkip" style="margin-top:8px">今天跳过</button>
    </div>`}

    <!-- 首页信息层级：1 个主入口 → 4 个常用入口 → 3 个次级链接 → 可折叠数据。
         节点 id / 路由 / 点击动作保持不变（PAGE-01 / 新手引导依赖这些锚点）。 -->
    <h2 class="sec">开始学习</h2>
    <a class="entry entry-hero" id="recGo" style="cursor:pointer"><span class="ei">${UiIcon.svg("target", 20)}</span>
      <span class="et"><b>今日推荐练习</b><small>按掌握度智能组卷 15 题 · 弱项优先</small></span><span class="go">›</span></a>

    <div class="entry-grid">
      <a class="entry" id="entryPractice" href="#/practice"><span class="ei">${UiIcon.svg("paper", 20)}</span>
        <span class="et"><b>去刷题</b><small>组卷 · 专项训练</small></span></a>
      <a class="entry" id="entryReview" href="#/review"><span class="ei">${UiIcon.svg("refresh", 20)}</span>
        <span class="et"><b>复习巩固</b><small>错题 ${s.wrong_count} · 待复习 ${s.review_due}</small></span></a>
      <a class="entry" id="entryAi" href="#/ai-ask"><span class="ei">${UiIcon.svg("chat", 20)}</span>
        <span class="et"><b>AI 答疑</b><small>考点 · 技巧 · 规划</small></span></a>
      <a class="entry" id="entryCards" href="#/cards"><span class="ei">${UiIcon.svg("cards", 20)}</span>
        <span class="et"><b>辨析卡记忆</b><small>${s.card_due || 0} 张词卡到期</small></span></a>
    </div>

    <div class="home-links">
      <a class="home-link" href="#/me">本周诊断</a>
      <a class="home-link" id="exportToday">导出今日报告</a>
      <a class="home-link" href="#/help">使用指南</a>
    </div>

    ${GoalRing.panel(s.goal)}

    <details class="card data-card" id="dataCard">
      <summary>
        <b>学习数据</b>
        <small>今日 ${s.today_answers} 题 · 正确率 ${rate}%</small>
        <span class="dc-arrow" aria-hidden="true">›</span>
      </summary>
      <div class="dc-body">
        <div class="rank-badge">
          <div class="rank-line">
            <span class="rank-name">${UiIcon.html("trophy", 15)}${esc(rank)}</span>
            <span class="muted">累计作答 ${s.answers_total} 题</span>
          </div>
          ${nextAt ? `
          <div class="rank-track"><span style="width:${rankPct}%"></span></div>
          <div class="muted" style="font-size:calc(12px * var(--fs))">距「${gameRank(nextAt)}」还差 ${nextAt - totalGraded} 题</div>
          ` : `<div class="muted" style="font-size:calc(12px * var(--fs));margin-top:6px">已登顶称号榜</div>`}
        </div>
        <div class="stat-grid" style="margin-top:12px">
          <div class="stat"><b>${s.today_answers}</b><span>今日作答 · 对 ${s.today_correct}</span></div>
          <div class="stat"><b>${s.streak} 天</b><span>连续学习</span></div>
          <div class="stat"><b>${totalRate}%</b><span>总正确率 · 共 ${s.answers_total} 题</span></div>
          <div class="stat"><b>${s.wrong_count}</b><span>待消灭错题</span></div>
          <div class="stat"><b>${focusMin} 分</b><span>今日专注</span></div>
          <div class="stat"><b>${UiIcon.html("flame", 14)}${Streak.n}</b><span>今日连对</span></div>
          <div class="stat"><b>${s.annihilated || 0}</b><span>累计歼灭错题</span></div>
          <div class="stat"><b>${s.today_guessed || 0}</b><span>今日蒙题</span></div>
        </div>
      </div>
    </details>`;

  const sx = $("#setupX");   // UX-02：关闭首次使用提示（当天不再显示）
  if (sx) sx.onclick = () => {
    Pref.set("setup_hide", todayStr());
    const c = $("#setupCard");
    if (c) c.remove();
  };
  const dg = $("#dailyGo");
  if (dg) dg.onclick = async () => {
    dg.disabled = true; dg.textContent = "抽题中…";
    try {
      const r = await api("/api/paper", { n: 1 });
      if (!r.ids.length) toast("题库暂不可用");
      else runPaper(r.ids, { title: "每日一题", daily: true });
    } finally { dg.disabled = false; dg.textContent = "抽今日一题"; }
  };
  const dskip = $("#dailySkip");
  if (dskip) dskip.onclick = () => {
    Pref.set("dskip", todayStr());
    DAILY_DONE = true;
    const card = $("#dailyCard");
    if (card) card.remove();
    toast("已跳过今日热身，可直接开始练习");
  };
  bindDraftCard(view);   // N1：续做卡片「继续 / 放弃」
  $("#exportToday").onclick = () => showReportPreview(s);
  let recBusy = false;   // UX-04：连点不重复组卷
  const runRecommend = async (btn) => {
    if (recBusy) return;
    recBusy = true;
    const old = btn ? btn.textContent : "";
    if (btn) { btn.disabled = true; btn.textContent = "组卷中…"; }
    try {
      const r = await api("/api/paper/adaptive", { n: 15 });
      if (!r.ids.length) {
        const msg = $("#homeCtaMsg");
        if (msg) msg.textContent = "题库暂无可用真题，请先导入题库";
        toast("题库暂无可用真题");
        return;
      }
      runPaper(r.ids, { title: "今日推荐练习" });
    } catch (e) {
      const msg = $("#homeCtaMsg");
      if (msg) msg.textContent = "组卷失败，请重试";
      toast("组卷失败：" + e.message);
    } finally {
      recBusy = false;
      if (btn && btn.isConnected) { btn.disabled = false; btn.textContent = old; }
    }
  };
  $("#recGo").onclick = () => runRecommend(null);
  bindMobileHomeCta(primaryAction, runRecommend);
  maybeBackupGuide(s);
  maybeOnboard();   // 首次进首页自动分步引导；#/help 重播走 guide_replay 标记
  return {s,pl};
}

/* 手机首页主操作：一次点击进入对应任务；异步拉队列/组卷时防重复提交 */
function bindMobileHomeCta(action, runRecommend) {
  const btn = $("#homeCtaBtn");
  if (!btn) return;
  const msg = $("#homeCtaMsg");
  let busy = false;
  btn.onclick = async () => {
    if (busy) return;
    if (msg) msg.textContent = "";
    if (action.kind === "draft") { draftResume(action.scope); return; }
    if (action.kind === "import") { location.hash = "#/import"; return; }
    if (action.kind === "cards") { PENDING_CARDS_DUE = true; location.hash = "#/cards"; return; }
    if (action.kind === "recommend") { runRecommend(btn); return; }
    if (action.kind === "review") {
      busy = true;
      const old = btn.textContent;
      btn.disabled = true;
      btn.textContent = "正在准备…";
      try {
        const r = await api("/api/reviews");
        const items = r.items || [];
        if (!items.length) {
          if (msg) msg.textContent = "今天没有到期错题，已刷新";
          route();
          return;
        }
        runPaper(items.map(i => i.id), {
          title: `今日复习（${items.length}）`,
          exitHash: "#/home",
          onFinish: markReviewDone,
        });
      } catch (e) {
        if (msg) msg.textContent = "加载失败，请重试";
        toast("加载失败：" + e.message);
      } finally {
        busy = false;
        if (btn.isConnected) { btn.disabled = false; btn.textContent = old; }
      }
    }
  };
}

/* 备份导出：App 内优先调起系统分享，浏览器环境回退为 HTTP 下载 */
async function exportBackup(includeKey) {
  const r = await api("/api/backup/export", { include_key: !!includeKey });
  const native = window.GoshorNative;
  if (native && native.shareFile) {
    native.shareFile(r.path);  // 系统分享面板：发微信 / 存网盘
    return { ...r, shared: true };
  }
  const a = document.createElement("a");
  a.href = "/api/backup/download?name=" + encodeURIComponent(r.name);
  a.download = r.name;
  document.body.appendChild(a); a.click(); a.remove();
  return { ...r, shared: false };
}

/* 方案三：备份引导弹窗——累计答题 ≥50 或首用满 7 天（先到为准），
   首页弹一次备份卡；关闭后 30 天内不再弹 */
function maybeBackupGuide(s) {
  const today = todayStr();
  if (!Pref.get("firstuse", "")) Pref.set("firstuse", today);
  const first = new Date(Pref.get("firstuse", today));
  const days = (Date.now() - first.getTime()) / 86400000;
  if ((s.answers_total || 0) < 50 && days < 7) return;
  const hide = Pref.get("bkguide_hide", "");
  if (hide && (Date.now() - new Date(hide).getTime()) / 86400000 < 30) return;
  const card = document.createElement("div");
  card.className = "card daily-door";
  card.id = "bkGuide";
  card.innerHTML = `
    <div class="door-title">${UiIcon.html("download", 15)}备份学习数据</div>
    <div class="muted">你已积累 ${s.answers_total} 次作答。卸载 App 会清空本机数据，
      建议导出备份（可发微信 / 存网盘），换机或重装后一键恢复。</div>
    <button class="btn btn-primary btn-block" id="bkGuideGo" style="margin-top:10px">立即备份</button>
    <button class="btn btn-ghost btn-block" id="bkGuideNo" style="margin-top:8px">暂不，30 天内不再提醒</button>`;
  view.insertBefore(card, view.firstChild);
  const dismiss = () => { Pref.set("bkguide_hide", todayStr()); card.remove(); };
  $("#bkGuideNo", card).onclick = dismiss;
  $("#bkGuideGo", card).onclick = async () => {
    const b = $("#bkGuideGo", card);
    b.disabled = true; b.textContent = "正在生成备份…";
    try {
      await exportBackup(false);
      toast("✅ 备份已生成");
    } catch (e) {
      toast("备份失败：" + e.message);
    }
    dismiss();
  };
}

/* U-9 拼今日报告并通过原生桥保存为 txt */
function buildTodayReport(s) {
  const totalGraded = s.answers_graded ?? s.answers_total;
  const todayGraded = s.today_graded ?? s.today_answers;
  const totalRate = totalGraded
    ? Math.round(s.answers_correct / totalGraded * 100) : 0;
  const todayRate = todayGraded
    ? Math.round(s.today_correct / todayGraded * 100) : 0;
  const focusMin = Math.round((s.today_focus || 0) / 60);
  const L = [];
  L.push(`╔════════════════════════════════╗`);
  L.push(`║     上岸自习室 · 今日学习报告     ║`);
  L.push(`║          ${todayStr()}           ║`);
  L.push(`╚════════════════════════════════╝`);
  L.push(``);
  L.push(`📊 今日战况`);
  L.push(`  作答 ${s.today_answers} 题 · 答对 ${s.today_correct} · 正确率 ${todayRate}%`);
  L.push(`  蒙题 ${s.today_guessed || 0} 次 · 专注 ${focusMin} 分钟`);
  L.push(`  连对 🔥${Streak.n}`);
  L.push(``);
  L.push(`📈 累计成绩`);
  L.push(`  总作答 ${s.answers_total} 题 · 总正确率 ${totalRate}%`);
  L.push(`  连续学习 ${s.streak} 天`);
  L.push(`  当前称号：${gameRank(totalGraded)}`);
  L.push(``);
  L.push(`⚔️ 错题前线`);
  L.push(`  待消灭 ${s.wrong_count} 题 · 累计歼灭 ${s.annihilated || 0} 题`);
  if ((s.module_stats || []).length) {
    L.push(``, `📚 各模块正确率`);
    s.module_stats.forEach(m =>
      L.push(`  ${m.module}　${m.rate}%（${m.n} 题）`));
  }
  L.push(``, `—— 由上岸自习室 App 生成`);
  return L.join("\n");
}

/* U-9 报告预览弹窗：先看再存/分享 */
function showReportPreview(s) {
  const text = buildTodayReport(s);
  const native = window.GoshorNative;
  const mask = document.createElement("div");
  mask.className = "rp-mask";
  mask.innerHTML = `
    <div class="rp-card">
      <div class="rp-head">今日学习报告</div>
      <pre class="rp-body">${esc(text)}</pre>
      <div class="rp-actions">
        <button class="btn btn-ghost rp-close">关闭</button>
        ${native && native.shareFile ? '<button class="btn btn-primary rp-share">分享</button>' : ''}
        <button class="btn btn-primary rp-save">保存到手机</button>
      </div>
    </div>`;
  document.body.appendChild(mask);
  const close = () => mask.remove();
  mask.addEventListener("click", e => { if (e.target === mask) close(); });
  $(".rp-close", mask).onclick = close;
  const sv = $(".rp-save", mask);
  if (sv) sv.onclick = async () => {
    sv.disabled = true; sv.textContent = "保存中…";
    await exportToday(s);
    close();
  };
  const sh = $(".rp-share", mask);
  if (sh) sh.onclick = async () => {
    const name = `上岸学习报告-${todayStr()}.txt`;
    if (native && native.saveTextFile) {
      const r = native.saveTextFile(name, text, "text/plain");
      if (typeof r === "string" && !r.startsWith("ERROR")) native.shareFile(r);
      else toast("保存失败，无法分享");
    }
  };
}

async function exportToday(s) {
  const text = buildTodayReport(s);
  const name = `上岸学习报告-${todayStr()}.txt`;
  const native = window.GoshorNative;
  if (native && native.saveTextFile) {
    const r = native.saveTextFile(name, text, "text/plain");
    if (typeof r === "string" && r.startsWith("ERROR")) toast("保存失败：" + r.slice(6));
    else toast(r || "已保存");
    return;
  }
  const blob = new Blob([text], { type: "text/plain;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = name; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 4000);
}

/* ---------- 刷题入口页 ---------- */

const FORMULA_TYPES = [
  ["zengliang", "增长量"], ["jiqi", "基期值"], ["zengsu", "增长率"],
  ["xian_bizhong", "现期比重"], ["ji_bizhong", "基期比重"], ["bi_cha", "比重差"],
  ["pingjun", "现期平均数"], ["pingjun_su", "平均数增速"], ["beishu", "倍数"],
  ["junian", "年均增量"], ["genian", "隔年增速"], ["zengliang_bj", "增量比较"],
];

async function renderPractice(auto = "") {
  const seq = routeSeq;
  const [facets, stats, drafts, tgt] = await Promise.all([
    (mFacetsCache ? Promise.resolve(mFacetsCache)
      : api("/api/facets").then(f => (mFacetsCache = f))),
    api("/api/stats").catch(() => ({})),
    DraftPaper.list(),
    api("/api/exam-targets").catch(() => null)
  ]);
  if (!routeAlive(seq)) return;   // 已切走：不覆盖新页面
  const targetCatalog = tgt && tgt.catalog;
  const targetCurrent = tgt && tgt.current;
  window.__mExamTargets = { catalog: targetCatalog, current: targetCurrent };
  const curT = targetCurrent || {};
  const targetScope = (curT.primary === "guokao" || curT.primary === "neimenggu")
    ? curT.primary : "";
  const targetPaper = targetScope ? (((curT.papers || {})[targetScope]) || "") : "";
  const targetBarHtml = targetCatalog
    ? `<div id="mPracticeTarget">${ExamTarget.barHtml(targetCatalog, targetCurrent, { mobile: true })}</div>`
    : "";
  const rateMap = {};
  (stats.module_stats || []).forEach(m => { rateMap[m.module] = m; });
  const heatCls = r => r < 40 ? "heat-r" : r < 70 ? "heat-y" : "heat-g";
  const mods = (facets.modules || []).filter(m => m && m !== "未分类");
  view.innerHTML = `
    ${targetBarHtml}
    ${draftCardHtml(drafts)}
    <div class="card">
      <h3>随机组卷</h3>
      <div class="cfg-label" style="margin-bottom:6px">模式</div>
      <div class="chips" id="pModes">
        <span class="chip on" data-mode="adaptive">智能推题</span>
        <span class="chip" data-mode="random">随机</span>
        <span class="chip" data-mode="sequential">顺序</span>
      </div>
      <div class="muted" style="font-size:calc(12px * var(--fs));margin:8px 0 0">智能模式按掌握度加权：错得多、久没练的题优先出现</div>
      <div class="cfg-label" style="margin:12px 0 6px">模块</div>
      <div class="chips" id="pMods">
        <span class="chip on" data-m="">全部</span>
        ${mods.map(m => {
          const st = rateMap[m];
          /* 选中态与热力色必须分开表达：
             此前把 heatCls 刷在 chip 自己的 class 上，而 .chip.heat-r 与 .chip.on
             同为 (0,2,0) 优先级、热力规则又写在后面 —— 结果已练过的模块（如
             判断推理 / 常识判断）无论选没选中都是红色，看着像"永远被选中、取消不掉"。
             现在 chip 背景只表示选中态，正确率改用标签前的热力圆点（与下方热力墙图例同款）。 */
          return `<span class="chip" data-m="${esc(m)}">${st ? `<i class="heat-dot ${heatCls(st.rate)}"></i>` : ""}${esc(m)}</span>`;
        }).join("")}
      </div>
      <div class="cfg-label" style="margin:12px 0 6px">考点（可选）</div>
      <input type="search" id="pKaodian" class="m-input" autocomplete="off"
             placeholder="如：图形推理 / 增长量" style="width:100%">
      <div style="display:flex;gap:8px;margin-top:12px">
        <span class="chip" data-n="5">5 题</span>
        <span class="chip on" data-n="10">10 题</span>
        <span class="chip" data-n="20">20 题</span>
      </div>
      <div class="cfg-label" style="margin:12px 0 6px">限时 / 考场模式</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap" id="pMins">
        <span class="chip on" data-min="0">不限时</span>
        <span class="chip" data-min="15">15 分</span>
        <span class="chip" data-min="30">30 分</span>
        <span class="chip" data-min="60">60 分</span>
        <span class="chip" id="examChip" data-exam="1">考场模式</span>
      </div>
      <div class="muted" style="font-size:calc(12px * var(--fs));margin:8px 0 0">考场模式＝标准化答题卡 + 交卷统一判分（可选限时）</div>
      <div id="pMsg" class="practice-quick-msg" role="status" aria-live="polite"></div>
      <div style="margin-top:14px"><button class="btn btn-primary btn-block" id="pGo">开始组卷</button></div>
    </div>
    <div class="card" id="examCard">
      <h3>真题套卷</h3>
      <p class="muted" style="margin:0 0 10px;font-size:calc(12px * var(--fs))">按当年卷面顺序整卷练习，自动计时；支持目标 / 年度 / 卷别 / 科目筛选</p>
      <div id="mCatFilters" style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">
        <select id="mCatTarget" class="m-input" style="flex:1 1 31%;min-width:92px"></select>
        <select id="mCatYear" class="m-input" style="flex:1 1 28%;min-width:84px"></select>
        <select id="mCatPaper" class="m-input" style="flex:1 1 36%;min-width:100px"></select>
        <select id="mCatSubject" class="m-input" style="flex:1 1 28%;min-width:84px">
          <option value="">全部科目</option><option value="行测">行测</option><option value="申论">申论</option>
        </select>
        <button class="btn btn-sm" id="mCatClear" type="button">清除筛选</button>
      </div>
      <input type="search" id="examQuery" class="m-input" autocomplete="off"
             placeholder="搜卷名 / 年份 / 区考 / 省考，如「2026 区考」" style="width:100%;margin-bottom:8px">
      <select id="examSel" class="exam-sel" style="width:100%;margin-bottom:8px"><option value="">加载中…</option></select>
      <div id="examMeta" class="muted" style="font-size:calc(12px * var(--fs));margin-bottom:6px"></div>
      <div id="examPreview" class="muted" style="font-size:calc(12px * var(--fs));margin-bottom:6px"></div>
      <div style="display:flex;gap:8px;margin-bottom:8px;flex-wrap:wrap">
        <button class="btn btn-sm" id="examReserve" type="button">留作模考</button>
        <button class="btn btn-sm" id="examRelease" type="button" style="display:none">解除留卷</button>
        <span id="examReserveMsg" class="muted" role="status" aria-live="polite" style="font-size:calc(12px * var(--fs))"></span>
      </div>
      <div id="examMsg" class="muted" role="status" aria-live="polite" style="font-size:calc(12px * var(--fs));margin-bottom:8px"></div>
      <button class="btn btn-primary btn-block" id="examGo" disabled>开始整卷</button>
    </div>
    <div class="card" id="reserveCard">
      <h3>我的留卷</h3>
      <div id="reserveList" class="muted" style="font-size:calc(12px * var(--fs));line-height:1.8">加载中…</div>
      <div id="reserveListMsg" class="muted" role="status" aria-live="polite" style="font-size:calc(12px * var(--fs));color:var(--amber)"></div>
    </div>
    <div class="card">
      <h3>考点正确率热力墙</h3>
      <p class="muted" style="margin:0 0 10px;font-size:calc(12px * var(--fs))">
        <span class="heat-dot heat-r"></span>&lt;40% 薄弱　
        <span class="heat-dot heat-y"></span>40-70% 一般　
        <span class="heat-dot heat-g"></span>&gt;70% 掌握（至少 3 题才上色）</p>
      ${mods.map(m => {
        const st = rateMap[m];
        const r = st ? st.rate : null;
        return `
        <button type="button" class="heat-row" data-m="${esc(m)}">
          <span class="heat-name">${esc(m)}</span>
          <span class="heat-track">
            <span class="heat-fill ${r == null ? "" : heatCls(r)}"
              style="width:${r == null ? 0 : r}%"></span>
          </span>
          <span class="heat-val">${r == null ? "待积累" : r + "%"}${st ? ` · ${st.n}题` : ""}</span>
        </button>`;
      }).join("")}
    </div>
    <div class="card">
      <h3>判断推理 · 考点专项</h3>
      <div id="kdBox" class="muted">考点加载中…</div>
    </div>
    <div class="card">
      <h3>资料分析 · 列式专项</h3>
      <p class="muted" style="margin:0 0 10px">只练列式不计算：看条件 → 判断题型 → 选列式</p>
      <div class="chips" id="fTypes">
        <span class="chip on" data-t="">全部题型</span>
        ${FORMULA_TYPES.map(([k, v]) => `<span class="chip" data-t="${k}">${v}</span>`).join("")}
      </div>
      <div style="margin-top:14px"><button class="btn btn-primary btn-block" id="fGo">开始列式（5题）</button></div>
    </div>`;

  if (targetCatalog) {
    ExamTarget.bindBar(targetCatalog, targetCurrent,
      () => { if (typeof route === "function") route(); else renderPractice(); });
  }
  let mod = "", n = 10, ftype = "", pmode = "adaptive";
  $$("#pModes .chip").forEach(c => c.onclick = () => {
    $$("#pModes .chip").forEach(x => x.classList.remove("on"));
    c.classList.add("on"); pmode = c.dataset.mode;
  });
  $$("#pMods .chip").forEach(c => c.onclick = () => {
    $$("#pMods .chip").forEach(x => x.classList.remove("on"));
    c.classList.add("on"); mod = c.dataset.m;
  });
  // 从学习计划「去练」进入：预选模块并自动组卷（#/paper/资料分析）
  if (auto) {
    const chip = $$("#pMods .chip").find(c => c.dataset.m === auto);
    if (chip) { chip.click(); setTimeout(() => { const g = $("#pGo"); if (g) g.click(); }, 60); }
  }
  $$("[data-n]").forEach(c => c.onclick = () => {
    $$("[data-n]").forEach(x => x.classList.remove("on"));
    c.classList.add("on"); n = +c.dataset.n;
  });
  let pMin = 0, pExam = false;
  $$("#pMins .chip").forEach(c => c.onclick = () => {
    if (c.id === "examChip") { pExam = !pExam; c.classList.toggle("on", pExam); return; }
    $$("#pMins .chip").forEach(x => { if (x.id !== "examChip") x.classList.remove("on"); });
    c.classList.add("on"); pMin = +c.dataset.min || 0;
  });
  $$("#fTypes .chip").forEach(c => c.onclick = () => {
    $$("#fTypes .chip").forEach(x => x.classList.remove("on"));
    c.classList.add("on"); ftype = c.dataset.t;
  });

  $("#pGo").onclick = async () => {
    const btn = $("#pGo");
    if (btn.disabled) return;
    const msg = $("#pMsg");
    if (msg) msg.textContent = "";
    btn.disabled = true; btn.textContent = "抽题中…";
    try {
      const path = pmode === "adaptive" ? "/api/paper/adaptive"
        : pmode === "sequential" ? "/api/paper/sequential" : "/api/paper";
      const kaodian = (($("#pKaodian") || {}).value || "").trim();
      const r = await api(path, {
        module: mod, kaodian, n,
        target: targetScope, paper: targetPaper,
      });
      if (!r.ids.length) {
        if (msg) msg.textContent = r.reason || (targetScope
          ? "当前目标范围暂无可用真题：可切换目标、换模块或考点，或使用「拓展联考」做自定义训练（规则待核对）"
          : "该范围暂无真题，请调整模块、考点或题量后再试");
        return toast(r.blocked_by_reservations ? "可用题已被留卷保护排除" : "该范围暂无真题");
      }
      // 题库凑不满时后端会从「同考点大类 → 同模块 → 全库」补真题（不 AI 生成）
      const want = r.requested || r.ids.length;
      if (typeof r.strict_pool === "number" && r.strict_pool < want && r.ids.length >= want) {
        toast(`该范围严格匹配只有 ${r.strict_pool} 道，已从题库补充到 ${want} 道`);
      }
      const label = pmode === "adaptive" ? "智能推题" : pmode === "sequential" ? "顺序练习" : "随机";
      runPaper(r.ids, pExam
        ? { title: "考场模式", examMode: true, minutes: pMin }
        : { title: mod ? `${mod} · ${label} ${n}题` : `${label} ${n} 题` });
    } catch (e) {
      if (msg) msg.textContent = "组卷失败，请重试";
      toast("组卷失败：" + e.message);
    } finally {
      if (btn.isConnected) { btn.disabled = false; btn.textContent = "开始组卷"; }
    }
  };

  // 真题套卷目录：目标 / 年度 / 卷别 / 科目 / 关键词筛选（服务端截断前过滤，保留上次选择）
  const FILTER_KEY = "goshore_exam_filter";
  const catTargets = (targetCatalog && targetCatalog.filter_targets) || [
    { id: "guokao", name: "国考" }, { id: "neimenggu", name: "内蒙古" },
    { id: "other", name: "拓展联考" }];
  const catTargetMap = Object.fromEntries(((targetCatalog && targetCatalog.targets) || []).map(t => [t.id, t]));
  const primaryTarget = curT.primary || "shiye_c";
  const defaultCatTarget = primaryTarget === "guokao" ? "guokao"
    : primaryTarget === "neimenggu" ? "neimenggu" : "other";
  let examItems = [], examItemMap = {};
  let examFilter = { target: defaultCatTarget, year: "", paper: "", subject: "", q: "" };
  try {
    const saved = JSON.parse(localStorage.getItem(FILTER_KEY) || "null");
    if (saved && typeof saved === "object") examFilter = { ...examFilter, ...saved };
  } catch (e) {}
  const mCatTarget = $("#mCatTarget"), mCatYear = $("#mCatYear"),
    mCatPaper = $("#mCatPaper"), mCatSubject = $("#mCatSubject");
  const fillPaperFilter = () => {
    const t = catTargetMap[mCatTarget.value] || null;
    const papers = t ? (t.papers || []) : [];
    const keep = examFilter.paper || "";
    mCatPaper.innerHTML = `<option value="">全部卷别</option>` + papers.map(p =>
      `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("");
    mCatPaper.value = papers.some(p => p.id === keep) ? keep : "";
    examFilter.paper = mCatPaper.value;
  };
  mCatTarget.innerHTML = `<option value="">全部目标</option>` + catTargets.map(t =>
    `<option value="${esc(t.id)}">${esc(t.name)}</option>`).join("");
  mCatTarget.value = catTargets.some(t => t.id === examFilter.target) ? examFilter.target : defaultCatTarget;
  examFilter.target = mCatTarget.value;
  const years = (facets.years || []).slice().sort().reverse();
  mCatYear.innerHTML = `<option value="">全部年度</option>` + years.map(y =>
    `<option value="${esc(y)}">${esc(y)} 年</option>`).join("");
  if (examFilter.year && years.includes(examFilter.year)) mCatYear.value = examFilter.year;
  else { examFilter.year = ""; mCatYear.value = ""; }
  mCatSubject.value = ["行测", "申论"].includes(examFilter.subject) ? examFilter.subject : "";
  examFilter.subject = mCatSubject.value;
  fillPaperFilter();

  const saveExamFilter = () => {
    try { localStorage.setItem(FILTER_KEY, JSON.stringify(examFilter)); } catch (e) {}
  };
  let previewSeq = 0;
  let examPreview = null;
  const updateExamMeta = () => {
    const sel = $("#examSel"), meta = $("#examMeta");
    if (!meta) return;
    const it = examItemMap[sel.value];
    if (!it) { meta.textContent = ""; loadExamPreview(); return; }
    const bits = [
      it.year ? `${it.year} 年` : "年度未标注",
      it.target_name + (it.paper_name ? ` · ${it.paper_name}` : ""),
      it.subject, it.status,
      `已收录 ${it.c} 题${it.expected ? ` / 规则 ${it.expected} 题` : ""}`,
      `规则来源：${it.rule_source || "待核对"}`,
    ];
    meta.textContent = bits.join(" · ") + (it.note ? ` · ${it.note}` : "");
    loadExamPreview();
  };
  const renderExamPreview = (p) => {
    const el = $("#examPreview");
    if (!el) return;
    if (!p || !p.ok) {
      el.textContent = "";
      const rb = $("#examRelease"); if (rb) rb.style.display = "none";
      return;
    }
    const bits = [
      `本题已答同题 ${p.answered_same}`, `仅同材料 ${p.only_material}`,
      `标识不全 ${p.missing_identifier}`, `独立首答 ${p.no_record}`,
      `留卷排除 ${p.reserved_excluded}`, `剩余候选 ${p.remaining_candidates}`,
      `完整性：已收录 ${p.c ?? p.total}${p.expected ? ` / 规则 ${p.expected}` : " / 规则待核对"}`,
    ];
    let txt = bits.join(" · ");
    if (p.reserved_self) txt += ` · 已留卷（v${p.reserved_self.version}）`;
    if (p.overlaps && p.overlaps.length) {
      txt += " · 与其他留卷重合：" + p.overlaps.map(o =>
        `《${o.exam}》${o.total} 题（同题 ${o.same_qid}/同材料 ${o.same_material}）`).join("；");
    }
    el.textContent = txt;
    const rb = $("#examRelease");
    if (rb) {
      rb.style.display = p.reserved_self ? "" : "none";
      if (p.reserved_self) rb.dataset.version = String(p.reserved_self.version);
    }
  };
  const loadExamPreview = async () => {
    const sel = $("#examSel");
    const exam = sel ? sel.value : "";
    const seq = ++previewSeq;
    if (!exam) { examPreview = null; renderExamPreview(null); return; }
    try {
      const p = await api("/api/exam-reservations/preview", { exam });
      if (seq !== previewSeq || !$("#examPreview")) return;
      examPreview = p;
      renderExamPreview(p);
    } catch (e) {
      if (seq !== previewSeq) return;
      examPreview = null;
      renderExamPreview(null);
    }
  };
  const renderReserveList = (items) => {
    const box = $("#reserveList");
    if (!box) return;
    if (!items || !items.length) {
      box.innerHTML = `<span>暂无留卷。选择一套真题卷后点「留作模考」，即可保护该卷不被其他模式提前抽到。</span>`;
      return;
    }
    box.innerHTML = items.map(it => {
      const miss = [];
      if (it.missing_qids && it.missing_qids.length) miss.push(`失联题号 ${it.missing_qids.length}`);
      if (it.missing_fps && it.missing_fps.length) miss.push(`失联材料 ${it.missing_fps.length}`);
      return `<div style="padding:5px 0;border-bottom:1px dashed var(--line)">
        <b>${esc(it.exam)}</b> <span class="tag">${esc(it.status_label)}</span>
        <div>版本 v${it.version} · 快照 ${it.qids_count} 题号/${it.fps_count} 材料 · 当前卷 ${it.current_count} 题${it.current_exam && it.current_exam !== it.exam ? `（关联：${esc(it.current_exam)}）` : ""}${miss.length ? " · " + miss.join(" / ") : ""}</div>
        <button class="btn btn-sm m-reserve-release" data-exam="${esc(it.exam)}" data-ver="${it.version}" style="margin-top:4px">解除留卷</button>
      </div>`;
    }).join("");
    $$(".m-reserve-release", box).forEach(b => b.onclick = async () => {
      if (!confirm(`解除留卷《${b.dataset.exam}》？解除后该卷题目会重新进入组卷候选池。`)) return;
      b.disabled = true;
      try {
        const r = await api("/api/exam-reservations", {
          action: "release", exam: b.dataset.exam, version: +b.dataset.ver,
        });
        const msg = $("#reserveListMsg");
        if (msg) msg.textContent = r.ok ? (r.released ? "已解除留卷" : "该留卷已解除") : (r.error || "解除失败");
      } catch (e) {
        const msg = $("#reserveListMsg"); if (msg) msg.textContent = "解除失败：" + e.message;
      }
      loadReservationList();
      loadExamPreview();
    });
  };
  const loadReservationList = async () => {
    try {
      const r = await api("/api/exam-reservations");
      if (!$("#reserveList")) return;
      renderReserveList(r.items || []);
    } catch (e) {
      const box = $("#reserveList");
      if (box) box.innerHTML = `<span>留卷列表加载失败</span>`;
    }
  };
  const doReserveExam = async (action) => {
    const exam = $("#examSel") ? $("#examSel").value : "";
    if (!exam) return;
    const msg = $("#examReserveMsg");
    try {
      const payload = { action, exam };
      if (action === "release") {
        const ver = ($("#examRelease") && $("#examRelease").dataset.version) ||
          (examPreview && examPreview.reserved_self && examPreview.reserved_self.version);
        if (!ver) return;
        payload.version = +ver;
      }
      const r = await api("/api/exam-reservations", payload);
      if (msg) msg.textContent = r.ok
        ? (action === "reserve" ? `已留作模考（v${r.item ? r.item.version : ""}）` : (r.released ? "已解除留卷" : "该留卷已解除"))
        : (r.error || "操作失败");
    } catch (e) {
      if (msg) msg.textContent = "操作失败：" + e.message;
    }
    await loadReservationList();
    await loadExamPreview();
  };
  const mExamReserveBtn = $("#examReserve");
  if (mExamReserveBtn) mExamReserveBtn.onclick = () => doReserveExam("reserve");
  const mExamReleaseBtn = $("#examRelease");
  if (mExamReleaseBtn) mExamReleaseBtn.onclick = () => doReserveExam("release");
  const renderExamOptions = () => {
    const sel = $("#examSel");
    if (!sel) return;
    if (!examItems.length) {
      sel.innerHTML = `<option value="">没有符合条件的试卷</option>`;
      const go = $("#examGo"); if (go) go.disabled = true;
      const meta = $("#examMeta");
      if (meta) meta.textContent = "当前筛选下暂无成套真题；可清除筛选、切换目标，或使用上方自定义组卷（规则待核对）。";
      return;
    }
    sel.innerHTML = examItems.map(e => {
      const bits = [`${e.c} 题`];
      if (e.year) bits.push(e.year);
      if (e.paper_short) bits.push(e.paper_short);
      bits.push(e.status);
      return `<option value="${esc(e.exam)}">${e.is_ai ? "【AI模拟】" : ""}${esc(e.exam)}（${esc(bits.join(" · "))}）</option>`;
    }).join("");
    const go = $("#examGo"); if (go) go.disabled = false;
    updateExamMeta();
  };
  let examLoadSeq = 0;
  const loadExams = async () => {
    const seq = ++examLoadSeq;
    const msg = $("#examMsg");
    if (msg) msg.textContent = "正在核查卷目…";
    const params = new URLSearchParams();
    Object.entries(examFilter).forEach(([k, v]) => { if (v) params.set(k, v); });
    params.set("limit", "600");
    try {
      const r = await api("/api/exams?" + params.toString());
      if (seq !== examLoadSeq || !$("#examSel")) return;
      examItems = r.items || [];
      examItemMap = Object.fromEntries(examItems.map(e => [e.exam, e]));
      renderExamOptions();
      if (msg) {
        const tName = mCatTarget.value ? (mCatTarget.options[mCatTarget.selectedIndex]?.text || "") : "全部目标";
        msg.textContent = `筛选后共 ${r.total} 套（显示 ${examItems.length} 套）· ${tName}` +
          (examFilter.year ? ` · ${examFilter.year} 年` : "") +
          (examFilter.paper ? ` · ${mCatPaper.options[mCatPaper.selectedIndex]?.text || ""}` : "") +
          (examFilter.subject ? ` · ${examFilter.subject}` : "") +
          (examFilter.q ? ` · 搜索「${examFilter.q}」` : "");
      }
    } catch (e) {
      if (seq !== examLoadSeq || !$("#examSel")) return;
      examItems = []; examItemMap = {};
      renderExamOptions();
      if (msg) msg.textContent = "卷目加载失败，请稍后重试";
    }
  };
  mCatTarget.onchange = () => { examFilter.target = mCatTarget.value; fillPaperFilter(); saveExamFilter(); loadExams(); };
  mCatYear.onchange = () => { examFilter.year = mCatYear.value; saveExamFilter(); loadExams(); };
  mCatPaper.onchange = () => { examFilter.paper = mCatPaper.value; saveExamFilter(); loadExams(); };
  mCatSubject.onchange = () => { examFilter.subject = mCatSubject.value; saveExamFilter(); loadExams(); };
  let examQTimer = null;
  const searchInput = $("#examQuery");
  if (searchInput) {
    searchInput.value = examFilter.q || "";
    searchInput.oninput = () => {
      examFilter.q = searchInput.value.trim();
      saveExamFilter();
      clearTimeout(examQTimer);
      examQTimer = setTimeout(loadExams, 220);
    };
  }
  $("#mCatClear").onclick = () => {
    examFilter = { target: "", year: "", paper: "", subject: "", q: "" };
    mCatTarget.value = ""; mCatYear.value = ""; mCatSubject.value = "";
    if (searchInput) searchInput.value = "";
    fillPaperFilter(); saveExamFilter(); loadExams();
  };
  $("#examSel").onchange = updateExamMeta;
  loadExams();
  loadReservationList();
  $("#examGo").onclick = async () => {
    const exam = $("#examSel").value;
    if (!exam) return;
    const btn = $("#examGo");
    btn.disabled = true; btn.textContent = "组卷中…";
    try {
      if (!examPreview || examPreview.exam !== exam) {
        try { examPreview = await api("/api/exam-reservations/preview", { exam }); } catch (e) {}
      }
      if (examPreview && examPreview.overlaps && examPreview.overlaps.length) {
        const txt = examPreview.overlaps.map(o =>
          `《${o.exam}》重合 ${o.total} 题（同题 ${o.same_qid} / 同材料 ${o.same_material}）`).join("；");
        if (!confirm(`当前卷与其他留卷存在重合：${txt}。开始后将按原卷顺序作答，确定开始？`)) return;
      }
      const r = await api("/api/exam-paper", { exam });
      if (!r.ids.length) return toast("该套卷没有可用题目");
      const metaBits = [];
      if (r.year) metaBits.push(`${r.year} 年`);
      if (r.paper_name) metaBits.push(r.paper_name);
      if (r.status) metaBits.push(r.status);
      const title = `${r.name}${metaBits.length ? " · " + metaBits.join(" · ") : ""} · 原卷`;
      runPaper(r.ids, {
        title, minutes: r.minutes, examMode: true, exam: r.name || exam,
        reservation: (examPreview && examPreview.reserved_self) || r.reserved_self || null,
        target: r.target || "", paper: r.paper || "", year: r.year || "",
      });
    } finally {
      const b = $("#examGo"); if (b) { b.disabled = false; b.textContent = "开始整卷"; }
    }
  };

  $("#fGo").onclick = async () => {
    const btn = $("#fGo");
    btn.disabled = true; btn.textContent = "出题中…";
    try {
      const types = ftype ? [ftype] : [];
      const r = await api("/api/formula/generate", { config: { types }, n: 5 });
      runFormula(r.items, { types });
    } finally {
      btn.disabled = false; btn.textContent = "开始列式（5题）";
    }
  };

  $$(".heat-row").forEach(row => row.onclick = async () => {
    const m = row.dataset.m;
    const r = await api("/api/paper", { module: m, n });
    if (!r.ids.length) return toast("该范围暂无真题");
    runPaper(r.ids, { title: `${m} · ${n}题` });
  });

  // 判断考点树
  try {
    const r = mKaodianTreeCache
      ? mKaodianTreeCache
      : (mKaodianTreeCache = await api("/api/kaodian-tree?module=" + encodeURIComponent("判断推理")));
    const kb = $("#kdBox");
    if (!kb) return;   // 已切走页面：不再往已卸载 DOM 写（否则会覆盖新页面）
    kb.innerHTML = (r.items || []).map(big => `
      <details class="kd">
        <summary>${esc(big.name)}<span class="n">${big.total} 题</span></summary>
        <div class="kd-body">
          <button class="btn kd-mix" data-k="${esc(big.name + " /")}">整个大类混合练（${big.total} 题）</button>
          ${big.children.map(c => `
            <div class="kd-row">
              <span class="kn">${esc(c.name)}（${c.n}）</span>
              <button class="btn kd-pick" data-k="${esc(c.prefix)}">练</button>
            </div>`).join("")}
        </div>
      </details>`).join("");
    $$(".kd-pick, .kd-mix").forEach(b => b.onclick = async () => {
      b.disabled = true;
      try {
        const res = await api("/api/paper", { module: "判断推理", kaodian: b.dataset.k, n: 10 });
        if (!res.ids.length) return toast("该考点暂无题目");
        runPaper(res.ids, { title: b.dataset.k.replace(" /", "") });
      } finally { b.disabled = false; }
    });
  } catch (e) {
    const kb = $("#kdBox");
    if (kb) kb.textContent = "考点加载失败";
  }
  bindDraftCard(view);   // N1：续做卡片「继续 / 放弃」
}

/* ---------- 做题流（真题组卷） ---------- */

/* ---------- 建议8：考场模式「涂卡练习」统一判分（与桌面端 app.js 同源） ----------
   考场模式不逐题判分：题目区的选择与答题卡「涂卡录入」都只是**录入答案**，
   交卷时按答题卡录入的答案一次性统一判分（资料分析材料读一次、答案最后一起涂）。
   返回 { items, ok, wrongIdx, blankIdx, judgedN }，并把 correct 写回 answers[i]。 */
/* settleExam(docs, answers) 已收敛到 /shared/settle.js
   （桌面与移动共用同一判分口径），由 index.html 在本文件之前加载。 */

async function runPaper(ids, opt = {}) {
  const seq = routeSeq;
  inRun = true;
  runFrom = location.hash;
  Pomo.mount();
  const exam = !!opt.examMode;   // 考场模式：答题卡 + 延迟结算
  $("#mTitle").textContent = opt.title || (exam ? "考场模式" : "做题中");
  view.innerHTML = `<div class="empty">题目加载中…</div>`;

  /* N1 断点续做：从「继续上次」进来时，题目以草稿为准（草稿里的题号/作答才算数） */
  const resumeScope = opt.resumeScope || "";
  let draft = null;
  if (resumeScope) {
    draft = await DraftPaper.get(resumeScope);
    if (draft && draft.ids && draft.ids.length) {
      ids = draft.ids.slice();
      if (draft.title) opt.title = draft.title;
      $("#mTitle").textContent = opt.title || (exam ? "考场模式" : "做题中");
    } else { draft = null; }
  }

  const res = await api("/api/docs/batch", { ids });
  if (!routeAlive(seq)) return;   // 加载期间已切走：不把做题页盖到新页面上
  const docs = res.items || [];
  if (!docs.length) { view.innerHTML = `<div class="empty">题目加载失败</div>`; return; }

  /* 草稿对齐：/api/docs/batch 会剔除已不存在的题，这里把 answers 按同样顺序对齐 */
  const align = draft ? draftAlign(ids, draft.state, docs.map(d => d.id)) : null;
  if (align && align.missing) toast(`有 ${align.missing} 题已不可用，已自动跳过`);
  /* EXAM-P0-002：开卷快照。续做草稿沿用原会话；旧草稿无会话则标记 legacy 开新会话。 */
  let runMeta = {};
  if (exam) {
    const ds = (draft && draft.state) || {};
    let sessionId = ds.session_id || "";
    const legacy = !!(ds.legacy || (resumeScope && !sessionId));
    const examName = ds.exam || opt.exam || opt.title || "";
    const reservation = ds.reservation || opt.reservation || null;
    if (!sessionId) {
      try {
        const sr = await api("/api/exam-session/open", {
          exam: examName, ids: docs.map(d => d.id),
          title: opt.title || examName, reservation, legacy,
        });
        if (sr && sr.ok) sessionId = sr.session_id;
      } catch (e) { /* 开卷快照失败不阻断作答 */ }
    }
    runMeta = { session_id: sessionId, exam: examName, reservation, legacy };
  }

  const answers = new Array(docs.length).fill(null);
  const marked = new Array(docs.length).fill(false);   // 答题卡标记
  if (align) {
    align.items.forEach((it, i) => {
      answers[i] = draftItemToAnswer(it);
      marked[i] = !!(it && it.marked);
    });
  }
  let cur = align ? align.cur : 0, t0 = Date.now(), qStart = Date.now();
  let finished = false, warned5 = false, cardOpen = false, daub = false;
  /* G4 单手翻题：开关取自设置（默认滑动开、音量键关，与设计一致） */
  const swipeOn = Pref.get("swipe_paging", true) !== false;
  const volumeOn = Pref.get("volume_keys", false) === true;
  let detachSwipe = null;
  let deadline = opt.minutes ? Date.now() + opt.minutes * 60000 : 0;
  if (draft && draft.state && draft.state.deadline) deadline = +draft.state.deadline || 0;
  let timerH = 0;
  /* 恢复的考场草稿若已过截止时间 → 不再二次确认，直接按「时间到」结算 */
  const autoSettle = !!(exam && deadline && Date.now() >= deadline);

  /* N1：本次运行的草稿生命周期。scope 优先用 resumeScope，保证续做不换 scope */
  const draftOn = DraftPaper.shouldDraft(docs.length, opt);
  if (draftOn) {
    DraftPaper.begin(resumeScope || draftScope(exam), opt.title || "本次练习",
                     docs.map(d => d.id), draftStateOf(answers, marked, cur, deadline, runMeta));
  }
  /** 把当前进度写进草稿（节流/心跳由 DraftPaper 内部处理） */
  function persist() {
    if (!draftOn) return;
    DraftPaper.touch(draftStateOf(answers, marked, cur, deadline, runMeta));
  }
  function fmtRemain() {
    if (!deadline) return "";
    const s = Math.max(0, Math.round((deadline - Date.now()) / 1000));
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  }
  function startTimer() {
    if (!deadline) return;
    clearInterval(timerH);
    timerH = safeInterval(() => {
      const el = $("#paperTimer");
      if (!el) { clearInterval(timerH); return; }
      if (Date.now() >= deadline) {
        clearInterval(timerH);
        if (inRun) { toast("时间到，自动交卷"); summary(); }
        return;
      }
      el.textContent = fmtRemain();
      el.classList.toggle("urgent", deadline - Date.now() < 60000);
      if (exam && !warned5 && deadline - Date.now() <= 5 * 60000) {
        warned5 = true;
        const blank = answers.filter(a => !(a && a.sel)).length;
        toast(`距交卷还有 5 分钟${blank ? `，尚有 ${blank} 题未作答` : ""}`, 5000);
      }
    }, 1000);
  }

  let guessedNow = false;

  /* ---------- G3 题目笔记（折叠入口 + 自动保存） ---------- */
  function bindNote(docId) {
    const slot = $("#noteSlot"), tg = $("#noteToggle");
    if (!slot || !tg) return;
    let loaded = false;
    tg.onclick = async () => {
      const open = slot.classList.toggle("open");
      tg.classList.toggle("on", open);
      if (open && !loaded) {
        loaded = true;
        const r = await NoteBox.load(docId);
        slot.innerHTML = NoteBox.html(docId, r.content);
        NoteBox.bind(docId, () => {});
      }
    };
  }

  /* ---------- G4 单手翻题：底部操作条 + 左右滑动 + 音量键 ---------- */
  function go(delta) {
    const nx = cur + delta;
    if (nx < 0) { toast("已经是第一题"); return; }
    if (nx >= docs.length) {
      if (exam) { toast("已经是最后一题，可点「交卷」"); return; }
      toast("已经是最后一题"); return;
    }
    show(nx);
  }
  let barEl = null;
  function bottomBarHtml() {
    return `<div class="q-bottom-bar" id="qBottomBar">
      <button class="btn qb-prev" id="qbPrev">← 上一题</button>
      <span class="qb-pos">${cur + 1} / ${docs.length}</span>
      <button class="btn btn-primary qb-next" id="qbNext">下一题 →</button>
    </div>`;
  }
  function ensureBar() {
    if (!swipeOn) {
      if (barEl && barEl.parentNode) barEl.remove();
      return;
    }
    if (!barEl) barEl = document.createElement("div");
    // show() 每次都用 view.innerHTML= 重写内容，会把上一屏的底栏从 DOM 里摘掉，
    // 因此这里每次都重新挂回，否则翻到第 2 题起底栏就消失了。
    view.appendChild(barEl);
    barEl.innerHTML = bottomBarHtml();
    const p = $("#qbPrev"), n = $("#qbNext");
    if (p) p.onclick = () => go(-1);
    if (n) n.onclick = () => go(1);
  }

  /* ---------- 标准化答题卡（考场模式 · 功能 2.4） ---------- */
  function cardStats() {
    const answered = answers.filter(a => a && a.sel).length;
    return { answered, blank: docs.length - answered, markedN: marked.filter(Boolean).length };
  }
  function cardHtml() {
    const st = cardStats();
    return `<div class="m-exam-card">
      <div class="m-card-head">
        <span class="ec-a">已答 ${st.answered}</span>
        <span class="ec-b">未答 ${st.blank}</span>
        <span class="ec-m">标记 ${st.markedN}</span>
        <button class="btn btn-sm ${daub ? "btn-primary" : ""}" id="daubBtn">${daub ? "退出涂卡" : "涂卡录入"}</button>
      </div>
      ${daub ? `<div class="exam-daub">
        <div class="muted" style="font-size:calc(12px * var(--fs));margin:2px 0 6px">直接点选项涂卡（题目区可只读）· 交卷后统一判分</div>
        ${docs.map((_, i) => {
          const a = answers[i];
          return `<div class="daub-row">
            <span class="daub-n">${i + 1}</span>
            <span class="daub-opts">${(docs[i].data.options || []).map(o =>
              `<b class="daub-o ${a && a.sel === o.label ? "on" : ""}" data-i="${i}" data-l="${esc(o.label)}">${esc(o.label)}</b>`).join("")}</span>
          </div>`;
        }).join("")}
      </div>`
      : `<div class="m-card-grid">
        ${docs.map((_, i) => {
          const a = answers[i];
          const cls = [i === cur ? "cur" : "", a && a.sel ? "done" : "blank", marked[i] ? "mark" : ""].filter(Boolean).join(" ");
          return `<span class="ec-cell ${cls}" data-i="${i}">${i + 1}${a && a.sel ? `<i>${esc(a.sel)}</i>` : ""}</span>`;
        }).join("")}
      </div>`}
    </div>`;
  }
  function bindCard() {
    $$(".ec-cell").forEach(c => c.onclick = () => { cardOpen = true; show(+c.dataset.i); });
    $$(".daub-o").forEach(b => b.onclick = () => {
      const i = +b.dataset.i;
      answers[i] = { sel: b.dataset.l, ms: answers[i] ? answers[i].ms : 0 };
      show(cur);
    });
    const db = $("#daubBtn");
    if (db) db.onclick = () => { daub = !daub; show(cur); };
  }

  function pick(el) {
    const i = cur, sel = el.dataset.label;
    answers[i] = (answers[i] && answers[i].sel === sel) ? null : { sel, ms: Date.now() - qStart };
    show(i);
  }

  function show(i) {
    cur = i; qStart = Date.now();
    guessedNow = false;
    const doc = docs[i], d = doc.data;
    const a = answers[i];
    view.innerHTML = `
      <div class="qhead">
        <button class="run-exit" id="runExit">‹ 退出</button>
        <span class="prog">第 ${i + 1} / ${docs.length} 题</span>
        ${deadline ? `<span class="paper-timer" id="paperTimer">${fmtRemain()}</span>` : `<span class="tag">${esc(doc.kaodian || doc.module || "")}</span>`}
        ${exam ? `<button class="run-card-btn" id="cardBtn">${cardOpen ? "收起卡" : "答题卡"}</button>` : ""}
      </div>
      ${exam && cardOpen ? cardHtml() : ""}
      ${d.material ? `<details class="material" open>
        <summary>本则资料 · 点击折叠/展开</summary>
        <div class="mat-body">${d.material}</div>
      </details>` : ""}
      <div class="stem">${normalizeStem(d.stem || "")}</div>
      ${(d.options || []).map(o => {
        if (exam) {
          const sel = a && a.sel === o.label;
          return `<div class="opt ${sel ? "sel" : ""}" data-label="${o.label}">
            <span class="ol">${o.label}</span><div class="opt-text">${rich(o.text)}</div>
          </div>`;
        }
        // N1：草稿还原出来的**已判**题直接把对错着色渲染，否则看起来像没答过
        const judged = !!(a && !a.skip && a.correct !== undefined);
        const cls = judged
          ? ["disabled", o.correct ? "correct" : "",
             (a.sel === o.label && !o.correct) ? "wrong" : ""].filter(Boolean).join(" ")
          : "";
        return `<div class="opt ${cls}" data-label="${o.label}">
          <span class="ol">${o.label}</span><div class="opt-text">${rich(o.text)}</div>
        </div>`;
      }).join("")}
      <div class="run-mini-actions">
        ${exam
          ? `<button class="btn btn-ghost ${marked[i] ? "on" : ""}" id="markBtn">${UiIcon.html("flag", 14)}${marked[i] ? "已标记" : "标记"}</button>`
          : `<button class="btn btn-ghost" id="guessBtn">${UiIcon.html("flag", 14)}蒙的</button>`}
        <button class="btn btn-ghost" id="skipBtn">${UiIcon.html("next", 14)}跳过</button>
        ${exam ? `<button class="btn btn-primary" id="finishBtn">交卷</button>` : ""}
      </div>
      <div id="anaBox"></div>
      <div class="note-toggle" id="noteToggle">${UiIcon.html("pen", 14)}我的笔记</div>
      <div id="noteSlot"></div>`;
    animIn(view);
    bindNote(doc.id);
    $("#runExit").onclick = exitRun;
    if (exam) {
      bindCard();
      const cb = $("#cardBtn"); if (cb) cb.onclick = () => { cardOpen = !cardOpen; show(cur); };
      const mb = $("#markBtn"); if (mb) mb.onclick = () => { marked[i] = !marked[i]; show(i); };
      const fb = $("#finishBtn"); if (fb) fb.onclick = () => summary();
      $$(".opt").forEach(el => el.onclick = () => pick(el));
    } else if (a && !a.skip && a.correct !== undefined) {
      renderAna(doc, d, a);   // N1：草稿还原出来的已判题，直接补解析与「下一题」
    } else {
      $$(".opt").forEach(el => el.onclick = () => judge(el, doc, d));
      $("#guessBtn").onclick = () => {
        guessedNow = !guessedNow;
        $("#guessBtn").classList.toggle("on", guessedNow);
      };
    }
    $("#skipBtn").onclick = () => {
      if (exam) { if (cur + 1 < docs.length) show(cur + 1); else summary(); return; }
      answers[cur] = { skip: true, ms: Date.now() - qStart };
      if (opt.daily) { Pref.set("dskip", todayStr()); DAILY_DONE = true; }
      if (cur + 1 < docs.length) show(cur + 1); else summary();
    };
    /* G4：底部操作条 + 左右滑动（每次重绘都要重新挂，因为 view.innerHTML 被换掉） */
    ensureBar();
    if (detachSwipe) { detachSwipe(); detachSwipe = null; }
    if (swipeOn) detachSwipe = SwipePaging.attach(view, { onPrev: () => go(-1), onNext: () => go(1) });
    if (volumeOn) SwipePaging.volumeHook(() => go(-1), () => go(1));
    persist();
    mountHintBar();
  }

  /** 已判题的解析框（正常作答与草稿还原共用，避免两处文案漂移） */
  function renderAna(doc, d, a) {
    const headMark = a.correct === true
      ? (a.guessed ? UiIcon.html("flag", 13) + "蒙对了 · 按未掌握安排复习" : "✓ 回答正确")
      : a.correct === false
        ? "✗ 正确答案 " + esc(((d.options || []).find(o => o.correct) || {}).label || "")
        : "⏳ 题库答案待补 · 本题不计分";
    const box = $("#anaBox");
    if (!box) return;
    box.innerHTML = `
      <div class="analysis"><b>${headMark}</b>
${rawHtml(String(d.official || "（暂无解析）").slice(0, 4000))}</div>
      <button class="btn btn-primary btn-block" id="nextBtn">
        ${cur + 1 < docs.length ? "下一题" : "查看结算"}</button>`;
    $("#nextBtn").onclick = () => cur + 1 < docs.length ? show(cur + 1) : summary();
    $("#nextBtn").scrollIntoView({ block: "nearest" });
  }

  async function judge(el, doc, d) {
    if (answers[cur]) return;
    const sel = el.dataset.label;
    const correctObj = (d.options || []).find(o => o.correct);
    // 三态：题库缺正确选项时 correct=null，保留作答但不判错。
    const correct = correctObj ? sel === correctObj.label : null;
    answers[cur] = { sel, correct, ms: Date.now() - qStart, guessed: guessedNow };
    $$(".opt").forEach(o => {
      o.classList.add("disabled");
      const opt = (d.options || []).find(x => x.label === o.dataset.label);
      if (opt && opt.correct) o.classList.add("correct");
    });
    if (correct === false) el.classList.add("wrong");
    api("/api/answer", {
      doc_id: doc.id, selected: sel, correct, ms: answers[cur].ms,
      guessed: guessedNow,
    }).then(r => {
      if (r && r.annihilated) {
        Snd.pop(); confetti(46);
        toast("错题歼灭 +1");
      }
    }).catch(() => {});
    if (opt.daily) DAILY_DONE = true;
    noteResult(correct);
    renderAna(doc, d, answers[cur]);
    persist();
  }

  let lastReport = null;
  let lastBatch = null;
  async function summary() {
    if (finished) return; finished = true;
    clearInterval(timerH);
    Pomo.unmount();
    clearHintBar();
    if (exam) {
      // 未答二次确认（N1：恢复的过期草稿已到点，直接结算不再打扰）
      const blank = answers.filter(x => !(x && x.sel)).length;
      if (blank > 0 && !autoSettle) {
        const markedN = marked.filter(Boolean).length;
        const extra = markedN ? `，其中 ${markedN} 题仍带标记` : "";
        if (!confirm(`还有 ${blank} 题未作答${extra}。实战中未答按错计分，确定交卷？`)) {
          finished = false; startTimer(); return;
        }
      }
      // 延迟结算（建议8）：按答题卡录入的答案统一判分 + 一次性批量落库
      const st = settleExam(docs, answers);
      if (st.items.length || runMeta.session_id) {
        try {
          const r = await api("/api/answer/batch", {
            items: st.items, session_id: runMeta.session_id || "",
          });
          lastBatch = r;
          if (r && r.annihilated && r.annihilated.length) toast(`错题歼灭 +${r.annihilated.length}`);
          if (r && r.reservation_released) toast("交卷成功，已自动解除对应留卷");
        } catch (e) {
          // 交卷失败：不清草稿、不丢本地判分，可再次点交卷重试（服务端幂等）
          finished = false;
          if (deadline && Date.now() < deadline) startTimer();
          toast("交卷失败，已保留草稿与本地判分，请重试", 6000);
          return;
        }
      }
      lastReport = (lastBatch && lastBatch.report) || null;
    }
    DraftPaper.clear();   // N1：交卷结算完成 → 清草稿，首页不再提示「继续上次」
    renderSummary();
  }

  function renderSummary() {
    const skippedN = answers.filter(a => a && a.skip).length;
    const done = answers.filter(a => a && !a.skip);
    const gradedN = done.filter(a => a.correct !== null).length;
    const ungradedN = done.length - gradedN;
    const ok = done.filter(a => a.correct === true).length;
    const used = Math.round((Date.now() - t0) / 1000);
    const wrongIdx = answers.map((a, i) => a && a.correct === false && !a.skip ? i : -1).filter(i => i >= 0);
    const blankIdx = answers.map((a, i) => (!a || !a.sel) && !(a && a.skip) ? i : -1).filter(i => i >= 0);
    view.innerHTML = `
      <div class="card result-card run-result">
        <div class="muted">${esc(opt.title || "本次练习")}</div>
        <div class="sum-num" style="color:${gradedN && ok / gradedN >= .6 ? "var(--green)" : "var(--cinnabar)"}">
          ${ok} / ${gradedN}</div>
        <div class="muted">已判分正确率 ${gradedN ? Math.round(ok / gradedN * 100) : 0}% · 用时 ${Math.floor(used / 60)}分${used % 60}秒</div>
        <div class="run-result-stats">
          <span><b>${docs.length}</b> 总题数</span>
          <span><b>${ok}</b> 答对</span>
          <span><b>${wrongIdx.length}</b> 答错</span>
          ${exam ? `<span><b>${blankIdx.length}</b> 未答</span>` : `<span><b>${skippedN}</b> 跳过</span>`}
        </div>
        ${skippedN ? `<div class="muted" style="margin-top:6px">${UiIcon.html("next", 13)}已跳过 ${skippedN} 题（不计入正确率）</div>` : ""}
        ${ungradedN ? `<div class="muted" style="margin-top:6px;color:var(--amber)">⏳ ${ungradedN} 题题库答案待补（保留作答，不计对错与错题本）</div>` : ""}
        ${exam && blankIdx.length ? `<div class="muted" style="margin-top:6px">○ 未作答 ${blankIdx.length} 题（按错计分）</div>` : ""}
        ${FirstAnswerReport.html(lastReport)}
      </div>
      ${wrongIdx.length ? `<h2 class="sec">错题回顾（${wrongIdx.length}）</h2>` +
        wrongIdx.map(i => `
          <div class="item run-wrong-item">
            <b>${esc(docs[i].title || "")}</b>
            <div class="meta">${esc(docs[i].kaodian || "")} · 你选 ${answers[i].sel}，正确 ${(docs[i].data.options.find(o => o.correct) || {}).label}</div>
            <button class="btn btn-sm run-review" data-i="${i}">查看解析</button>
            <button class="btn btn-sm run-guide" data-doc="${docs[i].id}">引导我想</button>
          </div>`).join("") : ""}
      ${exam && blankIdx.length ? `<h2 class="sec">未作答（${blankIdx.length}）</h2>` +
        blankIdx.map(i => `
          <div class="item run-wrong-item">
            <b>${esc(docs[i].title || "")}</b>
            <div class="meta">${esc(docs[i].kaodian || "")} · 正确 ${(docs[i].data.options.find(o => o.correct) || {}).label}</div>
            <button class="btn btn-sm run-review" data-i="${i}">查看解析</button>
            <button class="btn btn-sm run-guide" data-doc="${docs[i].id}">引导我想</button>
          </div>`).join("") : ""}
      <div class="run-result-actions">
        <button class="btn btn-block" onclick="location.hash='${opt.exitHash || "#/practice"}'">${opt.exitHash ? "返回分享页" : "返回刷题"}</button>
        ${wrongIdx.length ? `<button class="btn btn-primary btn-block" id="redoBtn">只练错题（${wrongIdx.length}）</button>` : ""}
        ${lastReport && lastReport.first_wrong_ids && lastReport.first_wrong_ids.length ? `<button class="btn btn-primary btn-block" id="mReviewFirstWrong">复盘 ${lastReport.first_wrong_ids.length} 道首答错题</button>` : ""}
        ${opt.exam ? `<button class="btn btn-block" id="mAnotherPaper">换材料再练</button>` : ""}
      </div>`;
    $$(".run-review").forEach(b => b.onclick = () => runPaper([docs[+b.dataset.i].id], { title: "错题解析" }));
    $$(".run-guide").forEach(b => b.onclick = () => (location.hash = `#/guide/${b.dataset.doc}`));
    const rb = $("#redoBtn");
    if (rb) rb.onclick = () => runPaper(wrongIdx.map(i => docs[i].id), { title: "错题重练" });
    const rfw = $("#mReviewFirstWrong");
    if (rfw) rfw.onclick = () => {
      const ids = (lastReport && lastReport.first_wrong_ids) || [];
      if (!ids.length) return;
      runPaper(ids.slice(), { title: `首答错题复盘（${ids.length} 题）`, exitHash: opt.exitHash });
    };
    const ap = $("#mAnotherPaper");
    if (ap) ap.onclick = async () => {
      ap.disabled = true;
      try {
        const params = new URLSearchParams();
        if (opt.target) params.set("target", opt.target);
        if (opt.year) params.set("year", opt.year);
        if (opt.paper) params.set("paper", opt.paper);
        params.set("limit", "50");
        const lr = await api("/api/exams?" + params.toString());
        const cand = (lr.items || []).find(e => e.exam !== opt.exam);
        if (!cand) return toast("当前范围暂无另一套可用原卷");
        const pr = await api("/api/exam-paper", { exam: cand.exam });
        if (!pr.ids || !pr.ids.length) return toast("该套卷暂无可用题目");
        runPaper(pr.ids, {
          title: pr.name, minutes: pr.minutes, examMode: true, exam: pr.name,
          target: pr.target || "", paper: pr.paper || "", year: pr.year || "",
          reservation: pr.reserved_self || null, exitHash: opt.exitHash,
        });
      } catch (e) {
        toast("换卷失败：" + e.message);
      } finally {
        if (ap.isConnected) ap.disabled = false;
      }
    };
    // 3.3 分享/PK：记录本卷结果，供「分享这组题」与 onFinish 回调使用
    LAST_PAPER = {
      ids: docs.map(d => d.id), title: opt.title || "本次练习",
      // 跳过与待补不计；未答仍按错计，保持与原分享口径一致。
      total: docs.length - skippedN - ungradedN, ok, ms: Date.now() - t0,
    };
    if (opt.onFinish) {
      try { opt.onFinish({ ...LAST_PAPER }); }
      catch (e) { /* 回调异常不影响结算展示 */ }
    }
  }

  if (autoSettle) {
    toast("该场考试时间已到，直接结算");
    summary();
    return;
  }
  show(cur);
  startTimer();
}

/* ---------- 做题流（列式专项） ---------- */

function runFormula(items, cfg) {
  inRun = true;
  Pomo.mount();
  $("#mTitle").textContent = "列式专项";
  let cur = 0, qStart = Date.now();
  const details = [];

  function show(i) {
    cur = i; qStart = Date.now();
    const it = items[i];
    view.innerHTML = `
      <div class="qhead">
        <button class="run-exit" id="runExit">‹ 退出</button>
        <span class="prog">第 ${i + 1} / ${items.length} 题</span>
        <span class="tag">${esc(it.type_name)}</span>
      </div>
      <div class="card"><div class="stem">${esc(it.context)}</div>
      <div class="stem"><b>${esc(it.q)}</b></div></div>
      ${it.options.map(o => `
        <div class="opt" data-label="${o.label}">
          <span class="ol">${o.label}</span><div class="opt-text">${rich(o.text)}</div>
        </div>`).join("")}
      <button class="btn btn-ghost btn-block" id="fSkipBtn">${UiIcon.html("next", 14)}跳过本题（不计对错）</button>
      <div id="anaBox"></div>`;
    animIn(view);
    mountHintBar();
    $("#runExit").onclick = exitRun;
    $("#fSkipBtn").onclick = () => {
      details[cur] = { skip: true, type: it.type, ms: Date.now() - qStart };
      if (cur + 1 < items.length) show(cur + 1); else finish();
    };
    $$(".opt").forEach(el => el.onclick = () => {
      if (details[cur]) return;
      const sel = el.dataset.label;
      const correct = sel === it.answer;
      details[cur] = { type: it.type, correct, ms: Date.now() - qStart };
      $$(".opt").forEach(o => {
        o.classList.add("disabled");
        if (o.dataset.label === it.answer) o.classList.add("correct");
      });
      if (!correct) el.classList.add("wrong");
      noteResult(correct);
      $("#anaBox").innerHTML = `
        <div class="analysis"><b>${correct ? "✓ 列式正确" : "✗ 正确列式 " + esc(it.answer)}</b>
${esc(it.tip || "")}</div>
        <button class="btn btn-primary btn-block" id="nextBtn">
          ${cur + 1 < items.length ? "下一题" : "查看结算"}</button>`;
      $("#nextBtn").onclick = () => cur + 1 < items.length ? show(cur + 1) : finish();
    });
  }

  async function finish() {
    Pomo.unmount();
    const skippedN = details.filter(d => d && d.skip).length;
    const judged = details.filter(d => d && !d.skip);
    const ok = judged.filter(d => d.correct).length;
    const avg = judged.length
      ? Math.round(judged.reduce((a, d) => a + d.ms, 0) / judged.length) : 0;
    api("/api/formula/result", {
      config: cfg, total: details.length, correct: ok, avg_ms: avg, details,
    }).catch(() => {});
    view.innerHTML = `
      <div class="card" style="text-align:center">
        <div class="muted">列式专项</div>
        <div class="sum-num" style="color:${judged.length && ok / judged.length >= .6 ? "var(--green)" : "var(--cinnabar)"}">
          ${ok} / ${judged.length}</div>
        <div class="muted">正确率 ${judged.length ? Math.round(ok / judged.length * 100) : 0}% · 平均 ${(avg / 1000).toFixed(1)} 秒/题</div>
        ${skippedN ? `<div class="muted" style="margin-top:6px">${UiIcon.html("next", 13)}已跳过 ${skippedN} 题（不计入正确率）</div>` : ""}
      </div>
      <div style="display:flex;gap:10px;margin-top:14px">
        <button class="btn btn-block" onclick="location.hash='#/practice'">返回刷题</button>
        <button class="btn btn-primary btn-block" id="againBtn">再来一组</button>
      </div>`;
    $("#againBtn").onclick = async () => {
      const r = await api("/api/formula/generate", { config: cfg, n: 5 });
      runFormula(r.items, cfg);
    };
  }

  show(0);
}

/* ---------- 复习 ---------- */

const WRONG_REASONS = ["知识盲区", "审题失误", "计算错误", "时间不够", "蒙猜"];

let reviewToken = 0;

async function renderReview() {
  const tok = ++reviewToken;
  const mode = location.hash.replace(/^#\//, "").split("/")[0] || "review";
  const subTabs = [["review", "今日复习"], ["wrong", "错题本"], ["marks", "收藏"]];
  view.innerHTML = `
    <div class="tab-strip">
      ${subTabs.map(([k, v]) =>
        `<div class="tab-chip ${k === mode ? "on" : ""}" data-m="${k}">${v}</div>`).join("")}
    </div>
    <div id="rvBody"></div>`;
  $$(".tab-chip").forEach(c => c.onclick = () => {
    const target = "#/" + c.dataset.m;
    if (location.hash === target) route();
    else location.hash = target;
  });
  const body = $("#rvBody");
  if (mode === "review") drawDue(body, tok);
  else if (mode === "wrong") drawWrong(body, tok);
  else drawMarks(body, tok);
}

/* 今日复习：到期列表 + 重做 */
async function drawDue(box, tok) {
  box.innerHTML = `<div class="empty">加载中…</div>`;
  let r, dash, weak;
  try {
    [r, dash, weak] = await Promise.all([
      api("/api/reviews"), api("/api/review/dashboard"),
      api("/api/essay/weak?due_only=1&limit=50").catch(() => ({ items: [] })),
    ]);
  } catch (e) {
    if (!live(box, tok, reviewToken)) return;
    box.innerHTML = `<div class="card"><h3>今日复习加载失败</h3><p class="muted">${esc((e && e.message) || "请稍后重试")}</p><button class="btn btn-primary btn-block" id="rvRetry">重试</button></div>`;
    const rb = $("#rvRetry");
    if (rb) rb.onclick = () => { const nt = ++reviewToken; drawDue(box, nt); };
    return;
  }
  if (!live(box, tok, reviewToken)) return;
  const items = r.items || [];
  const dueWeak = (weak && weak.items) || [];
  box.innerHTML = `
    <div class="card review-dashboard">
      <h3>错题复习驾驶舱</h3>
      <p class="muted" style="margin-top:-4px">先处理重复错误，再补齐未标注错因的题。</p>
      <div class="review-dashboard-stats">
        <div><b>${dash.due}</b><span>待复习</span></div><div><b>${dash.repeat}</b><span>重复错误</span></div><div><b>${dash.untagged}</b><span>未标错因</span></div><div><b>${dash.wrong_total}</b><span>当前错题</span></div>
      </div>
      <button class="btn btn-block" id="dashWrong">打开错题本</button>
      ${(() => {
        const ew = dash.essay_weak;
        const s = (ew && ew.summary) || null;
        if (!s || !s.total) return "";
        return `<div style="margin-top:10px;border-top:1px solid var(--line,#eee);padding-top:8px">
          <h4 style="margin:0 0 6px">申论失分点（${s.total} 条 · 今日到期 ${s.due}）</h4>
          ${(ew.items || []).slice(0, 5).map(it =>
            `<div class="meta">${esc(it.point_name)} · ${esc(it.reason || "")} · 缺 ${it.miss_count} 次${it.repeat ? " · 反复错" : ""}${it.last_result ? ` · 上次自评 ${it.last_result === "passed" ? "通过" : "未通过"}` : ""}${it.last_review_at ? ` · 下次 ${new Date(it.due_at * 1000).toLocaleDateString("zh-CN")}` : ""}</div>`
          ).join("")}
        </div>`;
      })()}
    </div>
    ${dueWeak.length ? `<div class="card" id="weakPanel">
      <h3>申论失分点复习</h3>
      <p class="muted" style="margin-top:-4px">今日到期 ${dueWeak.length} 条 · 回看题目与原答，补写后自评，排期自动更新</p>
      ${dueWeak.map(it => `<div class="item weak-item" data-id="${it.id}">
        <b>${esc(it.point_name)}</b>
        <div class="meta">${esc(it.reason || "")} · ${esc(it.last_status || "")} · 缺 ${it.miss_count} 次${it.repeat ? " · 反复错" : ""} · 第 ${it.stage} 档</div>
        <div class="row"><button class="btn weak-open" data-id="${it.id}">补写并自评</button></div>
      </div>`).join("")}
      <div id="weakBox"></div>
    </div>` : ""}
    ${items.length ? `<button class="btn btn-primary btn-block" id="rvAll">全部重练（${items.length}）</button>` : `<div class="empty">今日没有到期复习<br>做完新题错题会自动进入复习计划</div>`}
    ${items.map(it => `
      <div class="item">
        <b>${esc(it.title)}</b>
        <div class="meta">${esc(it.kaodian || it.module || "")} · 复习第 ${it.stage} 轮</div>
        <div class="row"><button class="btn rv-one" data-id="${it.id}">重做此题</button></div>
      </div>`).join("")}`;
  if ($("#rvAll")) $("#rvAll").onclick = () =>
    runPaper(items.map(it => it.id), {
      title: `今日复习（${items.length}）`, exitHash: "#/review", onFinish: markReviewDone,
    });
  $("#dashWrong").onclick = () => { location.hash = "#/wrong"; };
  $$(".rv-one").forEach(b => b.onclick = () =>
    runPaper([+b.dataset.id], { title: "复习重做" }));
  if (location.hash.includes("/weak")) {
    const wp = $("#weakPanel");
    if (wp) wp.scrollIntoView({ block: "start" });
  }

  async function openWeak(id) {
    const wbox = $("#weakBox");
    if (!wbox) return;
    wbox.innerHTML = `<div class="empty">加载中…</div>`;
    let d;
    try { d = await api("/api/essay/weak/" + id); }
    catch (e) {
      if (wbox.isConnected) wbox.innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`;
      return;
    }
    if (!wbox.isConnected) return;
    const g = d.grade, pts = (g && g.points) || [];
    wbox.innerHTML = `<div class="card" style="margin-top:10px;border-left:3px solid var(--cinnabar)">
      <h3 style="margin:0 0 6px">${esc(d.point_name)}</h3>
      <div class="meta">${esc(d.reason || "")} · 缺 ${d.miss_count} 次 · 第 ${d.stage} 档</div>
      ${d.capability ? `<div class="meta" style="margin-top:4px">能力：${esc(d.capability)}</div>` : ""}
      ${(d.occurrences || []).length ? `<div style="margin-top:8px"><b>按评分项追溯</b>${d.occurrences.slice(0, 4).map(o => `<div class="meta" style="padding:4px 0;border-bottom:1px dashed var(--line)">
        ${esc(o.task_title || o.task_id || "批改")} · ${esc(o.status || "")} · ${esc(o.score)}/${esc(o.full)} · <a href="#/grade/${o.grade_id}">#${o.grade_id}</a>
        <div>原题：${esc((o.question || "").slice(0, 70))}</div>
        ${o.evidence && o.evidence.paragraph_label ? `<div>证据：${esc(o.evidence.paragraph_label)}${o.evidence.located === false ? "（待核）" : ""}</div>` : ""}
        ${o.answer_quote ? `<div>原答：${esc(o.answer_quote)}</div>` : ""}
      </div>`).join("")}</div>` : ""}
      ${(d.rewrite_versions || []).length ? `<div style="margin-top:8px"><b>补写版本</b>${d.rewrite_versions.slice(-4).map(v => `<div class="meta">v${esc(v.version)} · ${v.parent_submission_id ? "补写" : "原答"} · ${esc((v.answer || "").slice(0, 48))}${v.grade_id ? ` · <a href="#/grade/${v.grade_id}">#${v.grade_id}</a>` : ""}</div>`).join("")}</div>` : ""}
      ${(d.retest_tasks || []).length ? `<div style="margin-top:8px"><b>新材料复测</b><div class="m-topic-chips" style="margin-top:4px">${d.retest_tasks.slice(0, 4).map(t => `<a href="#/topics/${encodeURIComponent(t.task_id)}">${esc(t.topic_title)} · ${esc(t.code)}</a>`).join("")}</div></div>` : ""}
      ${g ? `
        <div style="margin-top:8px"><b>题目</b><div class="md-body">${md(g.question || "")}</div></div>
        <div style="margin-top:8px"><b>原答</b><div class="md-body">${md(g.answer || "")}</div></div>
        ${pts.length ? `<div style="margin-top:8px"><b>批改要点</b>${pts.map(p => `<div class="meta">${p.status === "命中" ? "✅" : p.status === "部分命中" ? "◐" : "❌"} ${esc(p.name || "")} · ${esc(p.status || "")}${p.comment ? " · " + esc(p.comment) : ""}</div>`).join("")}</div>` : ""}
        <div style="margin-top:8px"><a class="btn btn-sm" href="#/grade/${g.id}">查看原批改（#${g.id}）</a></div>
      ` : `<div class="empty" style="margin-top:8px">${esc(d.grade_hint || "关联的批改记录已不存在，仍可补写并自评。")}</div>`}
      ${d.last_review_at ? `<div class="meta" style="margin-top:6px">上次自评：${d.last_result === "passed" ? "通过" : "未通过"} · 补写：${esc(d.last_rewrite || "（未填写）")}</div>` : ""}
      <textarea id="weakRewrite" rows="5" placeholder="补写缺失要点" style="width:100%;margin:8px 0">${esc(d.last_rewrite || "")}</textarea>
      <div class="row" style="display:flex;gap:8px;flex-wrap:wrap">
        <button class="btn btn-primary" id="weakPass">自评通过</button>
        <button class="btn" id="weakFail">未通过</button>
      </div>
      <div id="weakMsg" class="meta" style="margin-top:6px"></div>
    </div>`;
    const submit = async passed => {
      const msg = wbox.querySelector("#weakMsg");
      const rewrite = (wbox.querySelector("#weakRewrite").value || "").trim();
      wbox.querySelector("#weakPass").disabled = true;
      wbox.querySelector("#weakFail").disabled = true;
      msg.textContent = "保存中…";
      try {
        const r = await api("/api/essay/weak/review", { id: d.id, passed, rewrite });
        const it = r.item;
        const days = Math.max(1, Math.round((it.due_at - Date.now() / 1000) / 86400));
        msg.textContent = `已保存：${passed ? "通过" : "未通过"} · 第 ${it.stage} 档 · 下次约 ${days} 天后`;
        const row = document.querySelector(`.weak-item[data-id="${d.id}"] .meta`);
        if (row) row.textContent = `${it.reason || ""} · 上次自评 ${passed ? "通过" : "未通过"} · 第 ${it.stage} 档 · 下次 ${new Date(it.due_at * 1000).toLocaleDateString("zh-CN")}`;
      } catch (e) {
        msg.textContent = "保存失败：" + e.message;
        wbox.querySelector("#weakPass").disabled = false;
        wbox.querySelector("#weakFail").disabled = false;
      }
    };
    wbox.querySelector("#weakPass").onclick = () => submit(true);
    wbox.querySelector("#weakFail").onclick = () => submit(false);
  }
  $$(".weak-open").forEach(b => b.onclick = () => openWeak(+b.dataset.id));
}

/* 错题本：错因标注 + AI 预归因 + 重做 */
/* 错因分布圆环（纯内联 SVG，不引图表库） */
const M_DONUT_COLORS = ["#b3402f", "#c98a2e", "#5e7a5a", "#43546b", "#8a6fa8", "#9a9a9a"];

function mReasonDonut(items) {
  const data = (items || []).filter(x => x.c > 0);
  const total = data.reduce((a, b) => a + b.c, 0);
  if (!total) return "";
  const R = 46, r = 27, C = 60;
  let acc = 0;
  const arcs = data.map((d, i) => {
    const frac = d.c / total;
    const a0 = acc * 2 * Math.PI - Math.PI / 2;
    acc += frac;
    const a1 = acc * 2 * Math.PI - Math.PI / 2;
    const col = M_DONUT_COLORS[i % M_DONUT_COLORS.length];
    if (frac >= 0.999) {
      return `<circle cx="${C}" cy="${C}" r="${(R + r) / 2}" fill="none"
                stroke="${col}" stroke-width="${R - r}"/>`;
    }
    const pt = (rad, ang) => [C + rad * Math.cos(ang), C + rad * Math.sin(ang)];
    const [x0, y0] = pt(R, a0), [x1, y1] = pt(R, a1);
    const [x2, y2] = pt(r, a1), [x3, y3] = pt(r, a0);
    const large = frac > 0.5 ? 1 : 0;
    return `<path d="M${x0.toFixed(2)} ${y0.toFixed(2)}
      A${R} ${R} 0 ${large} 1 ${x1.toFixed(2)} ${y1.toFixed(2)}
      L${x2.toFixed(2)} ${y2.toFixed(2)}
      A${r} ${r} 0 ${large} 0 ${x3.toFixed(2)} ${y3.toFixed(2)} Z" fill="${col}"/>`;
  }).join("");
  const legend = data.map((d, i) => `
    <div style="display:flex;align-items:center;gap:8px;font-size:calc(13px * var(--fs));padding:3px 0">
      <span style="width:10px;height:10px;border-radius:2px;background:${M_DONUT_COLORS[i % M_DONUT_COLORS.length]}"></span>
      <span style="flex:1">${esc(d.reason)}</span>
      <b>${d.c}</b>
      <span class="muted" style="font-size:calc(12px * var(--fs))">${Math.round(d.c / total * 100)}%</span>
    </div>`).join("");
  return `<div class="card">
    <h3>错因分布</h3>
    <div class="donut-row">
      <svg class="donut-svg" viewBox="0 0 120 120" width="100%"
           role="img" aria-label="错因分布圆环">
        ${arcs}
        <text x="${C}" y="${C - 1}" text-anchor="middle" style="font-size:calc(19px * var(--fs))" font-weight="700" fill="var(--ink-1)">${total}</text>
        <text x="${C}" y="${C + 14}" text-anchor="middle" style="font-size:calc(10px * var(--fs))" fill="var(--ink-3)">道错题</text>
      </svg>
      <div class="donut-legend">${legend}</div>
    </div>
  </div>`;
}

async function drawWrong(box, tok) {
  box.innerHTML = `<div class="empty">加载中…</div>`;
  const [wr, rmap, dist, aiMap] = await Promise.all([
    api("/api/wrong-book"), api("/api/wrong-reasons"),
    api("/api/wrong-reason/distribution").catch(() => ({ items: [] })),
    api("/api/wrong-reason/ai-map").catch(() => ({ items: {} })),
  ]);
  if (!live(box, tok, reviewToken)) return;
  const wrongs = wr.items || [];
  const ai = aiMap.items || {};
  if (!wrongs.length) {
    box.innerHTML = `<div class="empty">暂无错题，继续保持</div>`;
    return;
  }

  const reasonChips = (w) => `
    <div class="chips reason-chips">
      ${WRONG_REASONS.map(r =>
        `<span class="chip ${rmap[w.id] === r ? "on" : ""}" data-id="${w.id}" data-r="${esc(r)}">${r}</span>`).join("")}
      ${rmap[w.id] ? `<span class="chip reason-clear" data-id="${w.id}">清除</span>` : ""}
    </div>`;

  box.innerHTML = `
    <button class="btn btn-primary btn-block" id="wAll">错题全部重练（${wrongs.length}）</button>
    <div class="wb-tools">
      <label class="check"><input type="checkbox" id="wbAll"/> 全选</label>
      <button class="btn btn-sm" id="wbExport">导出/打印（0）</button>
      <span class="muted">生成可打印页，分享后用浏览器打开即可打印</span>
    </div>
    ${mReasonDonut(dist.items)}
    ${wrongs.map(w => `
      <div class="item">
        <b><label class="wb-pick-wrap"><input type="checkbox" class="wb-pick" data-id="${w.id}"/></label> ${esc(w.title)}${w.annihilated ? ` <span class="anni-flag" title="变式歼灭已通过">${UiIcon.svg("target", 13)}</span>` : ""}</b>
        <div class="meta">${esc(w.kaodian || w.module || "")} · 错 ${w.wrongs}/${w.tries} 次 · 上次选 ${esc(w.last_selected || "-")}</div>
        <input class="wn-note" data-id="${w.id}"
          placeholder="一句话记下坑因，如：把基期当现期（失焦即存）"
          value="${esc(rmap[w.id] || "")}">
        ${reasonChips(w)}
        ${ai[w.id] ? `<div class="muted" style="font-size:calc(12px * var(--fs));margin-top:6px">
          <b>AI 归因：${esc(ai[w.id].category)}</b>${ai[w.id].specific ? ` · ${esc(ai[w.id].specific)}` : ""}
          ${ai[w.id].advice ? `<div>建议：${esc(ai[w.id].advice)}</div>` : ""}
        </div>` : ""}
        <div class="row">
          <button class="btn w-ai" data-id="${w.id}">AI 预归因</button>
          <button class="btn w-guide" data-id="${w.id}">引导我想</button>
          <button class="btn w-one" data-id="${w.id}">重做此题</button>
          <button class="btn w-out" data-id="${w.id}">移出</button>
        </div>
        <div class="row"><button class="btn btn-primary btn-block w-anni" data-id="${w.id}">${UiIcon.html("target", 14)}${w.annihilated ? "再歼灭一轮" : "变式歼灭（AI 出 3 题）"}</button></div>
      </div>`).join("")}`;

  $("#wAll").onclick = () =>
    runPaper(wrongs.map(w => w.id), { title: `错题重练（${wrongs.length}）` });

  /* G5 错题导出：勾选 → 生成可打印 HTML → 存文件并走系统分享 */
  const picked = new Set();
  const syncPick = () => {
    const btn = $("#wbExport");
    if (btn) btn.textContent = `导出/打印（${picked.size}）`;
  };
  $$(".wb-pick").forEach(c => c.onchange = () => {
    if (c.checked) picked.add(+c.dataset.id); else picked.delete(+c.dataset.id);
    syncPick();
  });
  const allBox = $("#wbAll");
  if (allBox) allBox.onchange = () => {
    $$(".wb-pick").forEach(c => { c.checked = allBox.checked; });
    picked.clear();
    if (allBox.checked) wrongs.forEach(w => picked.add(w.id));
    syncPick();
  };
  const expBtn = $("#wbExport");
  if (expBtn) expBtn.onclick = async () => {
    const ids = [...picked].slice(0, 200);
    if (!ids.length) return toast("先勾选要导出的错题（可点「全选」）");
    if (picked.size > 200) toast("单次最多导出 200 题，已取前 200 题");
    expBtn.disabled = true;
    expBtn.textContent = "生成中…";
    try {
      const p = new URLSearchParams({
        doc_ids: ids.join(","), heading: "错题本导出", with_answer: "1",
      });
      const r = await fetch("/api/export/print?" + p.toString());
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const html = await r.text();
      const name = `错题本-${todayStr()}.html`;
      const native = window.GoshorNative;
      if (native && native.saveTextFile) {
        const fp = native.saveTextFile(name, html, "text/html");
        if (typeof fp === "string" && !fp.startsWith("ERROR")) {
          if (native.shareFile) native.shareFile(fp);
          else toast("已保存：" + fp);
        } else {
          toast("保存失败：" + String(fp).slice(6));
        }
      } else {
        const blob = new Blob([html], { type: "text/html;charset=utf-8" });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = name; a.click();
        safeTimeout(() => URL.revokeObjectURL(a.href), 4000);
        toast("已下载导出页，用浏览器打开后打印");
      }
    } catch (e) {
      toast("导出失败：" + e.message);
    } finally {
      expBtn.disabled = false;
      syncPick();
    }
  };
  $$(".reason-chips .chip").forEach(c => c.onclick = async () => {
    if (c.classList.contains("reason-clear")) {
      await api("/api/wrong-reason", { doc_id: +c.dataset.id, reason: "" });
      delete rmap[c.dataset.id];
    } else {
      await api("/api/wrong-reason", { doc_id: +c.dataset.id, reason: c.dataset.r });
      rmap[c.dataset.id] = c.dataset.r;
    }
    drawWrong(box, tok);
  });
  $$(".w-ai").forEach(b => b.onclick = async () => {
    b.disabled = true; b.textContent = "分析中…";
    try {
      const r = await api("/api/wrong-reason/ai-suggest", { doc_id: +b.dataset.id });
      // 结构化归因落库后重渲染（AI 分类不写入手填输入框）
      if (r.ok) { toast(`AI 归因：${r.category || r.reason}`); drawWrong(box, tok); }
      else toast(r.error || "未能判定，请手动标注");
    } finally {
      b.disabled = false; b.textContent = "AI 预归因";
    }
  });
  $$(".w-one").forEach(b => b.onclick = () =>
    runPaper([+b.dataset.id], { title: "错题重做" }));
  $$(".w-guide").forEach(b => b.onclick = () =>
    (location.hash = `#/guide/${b.dataset.id}`));
  // 移出错题本：两步确认（不依赖 WebView 的 confirm 对话框）
  $$(".w-out").forEach(b => b.onclick = async () => {
    if (!b.dataset.armed) {
      b.dataset.armed = "1"; b.textContent = "确认移出";
      safeTimeout(() => {
        if (b.isConnected) { delete b.dataset.armed; b.textContent = "移出"; }
      }, 3000);
      return;
    }
    try {
      await api("/api/wrong-book/dismiss", { doc_id: +b.dataset.id });
      toast("已移出错题本");
      drawWrong(box, tok);
    } catch (e) { toast("操作失败：" + e.message); }
  });
  $$(".w-anni").forEach(b => b.onclick = () =>
    annihilateFlow(+b.dataset.id, box, tok));
  $$(".wn-note").forEach(inp => {
    const save = async () => {
      const v = inp.value.trim();
      if ((rmap[inp.dataset.id] || "") === v) return;
      try {
        await api("/api/wrong-reason", { doc_id: +inp.dataset.id, reason: v });
        rmap[inp.dataset.id] = v;
      } catch (e) { toast("保存失败"); }
    };
    inp.onblur = save;
    inp.onkeydown = e => {
      if (e.key === "Enter") { e.preventDefault(); inp.blur(); }
    };
  });
}

/* ⚔ 变式歼灭闭环：AI 归因 → 变式连做 → 全对歼灭（全屏弹层） */
function annihilateFlow(docId, wrongBox, wrongTok) {
  if (!navigator.onLine) return toast("当前离线，无法生成变式题");
  const mask = document.createElement("div");
  mask.className = "anni-mask";
  mask.innerHTML = `
    <div class="anni-panel">
      <button class="anni-x" id="anniX">×</button>
      <div id="anniBody"></div>
    </div>`;
  document.body.appendChild(mask);
  const body = $("#anniBody", mask);
  let closed = false;
  const close = () => { closed = true; mask.remove(); };
  $("#anniX", mask).onclick = close;

  const failView = msg => {
    body.innerHTML = `
      <div class="anni-result">
        <div class="anni-trophy">${UiIcon.svg("trophy", 52)}</div>
        <h3>没能开始歼灭</h3>
        <p>${esc(msg)}</p>
        <button class="btn btn-primary btn-block" id="anniFailBtn">知道了</button>
      </div>`;
    $("#anniFailBtn", body).onclick = close;
  };

  body.innerHTML = `
    <div class="anni-loading">
      <div class="anni-spin"></div>
      <h3>AI 正在备课</h3>
      <p>归因错因 · 并发生成变式题<br>约需 20–60 秒，请稍候</p>
    </div>`;

  Promise.race([
    api("/api/annihilate/start", { doc_id: docId }),
    new Promise((_, rej) => safeTimeout(() => rej(new Error("生成超时（120 秒），请稍后重试")), 120000)),
  ]).then(r => {
    if (closed) return;
    if (!r.ok) { failView(r.error || "生成失败，请重试"); return; }
    let idx = 0, passedAll = true;
    const tag = r.reason ? `<span class="chip on">${esc(r.reason)}</span>` : "";
    const renderQ = () => {
      if (idx >= r.items.length) return showResult(passedAll);
      const q = r.items[idx];
      body.innerHTML = `
        <div class="anni-head">
          <span class="anni-prog">${UiIcon.html("target", 14)}第 ${idx + 1}/${r.items.length} 题</span>
          <span class="anni-tip">${tag} ${esc(r.tip || "")}</span>
        </div>
        <div class="anni-stem">${md(q.stem)}</div>
        <div class="anni-opts">
          ${q.options.map(o => `<div class="opt anni-opt" data-label="${o.label}"><span class="ol">${o.label}</span><span class="opt-text">${esc(o.text)}</span></div>`).join("")}
        </div>
        <div class="anni-exp"></div>`;
      let done = false;
      $$(".anni-opt", body).forEach(op => op.onclick = () => {
        if (done) return;
        done = true;
        const right = op.dataset.label === q.answer;
        if (!right) passedAll = false;
        $$(".anni-opt", body).forEach(o => {
          o.classList.add("disabled");
          if (o.dataset.label === q.answer) o.classList.add("correct");
          if (o === op && !right) o.classList.add("wrong");
        });
        const exp = $(".anni-exp", body);
        exp.innerHTML = `
          <div class="analysis"><b>${right ? "✓ 答对了" : "✗ 答错了，正解 " + esc(q.answer)}</b>
${rawHtml(String(q.analysis || "（AI 未给出解析）"))}</div>
          <button class="btn btn-primary btn-block" id="anniNext">${idx + 1 < r.items.length ? "下一题" : "查看结果"}</button>`;
        $("#anniNext", exp).onclick = () => { idx++; renderQ(); };
        $("#anniNext", exp).scrollIntoView({ block: "nearest" });
      });
    };
    const showResult = pass => {
      if (pass) {
        api("/api/annihilate/finish", { doc_id: docId }).catch(() => {});
        Snd.pop(); confetti(60);
      }
      body.innerHTML = pass ? `
        <div class="anni-result">
          <div class="anni-trophy">${UiIcon.svg("trophy", 52)}</div>
          <h3>变式歼灭成功！</h3>
          <p>${r.items.length} 道同考点变式题全部答对，<br>这道错题算真正拿下了。</p>
          <button class="btn btn-primary btn-block" id="anniDone">完成</button>
        </div>` : `
        <div class="anni-result">
          <div class="anni-trophy">${UiIcon.svg("trophy", 52)}</div>
          <h3>还差一口气</h3>
          <p>有变式题答错，考点还没彻底掌握，<br>建议看完解析后再来一轮。</p>
          <button class="btn btn-primary btn-block" id="anniAgain">再来一轮</button>
          <button class="btn btn-block" id="anniClose2">关闭</button>
        </div>`;
      const doneBtn = $("#anniDone", body);
      if (doneBtn) doneBtn.onclick = () => {
        close();
        if (location.hash === "#/wrong") route();
      };
      const againBtn = $("#anniAgain", body);
      if (againBtn) againBtn.onclick = () => { close(); annihilateFlow(docId, wrongBox, wrongTok); };
      const close2 = $("#anniClose2", body);
      if (close2) close2.onclick = close;
    };
    renderQ();
  }).catch(e => {
    if (!closed) failView(String((e && e.message) || e));
  });
}

/* 收藏 */
async function drawMarks(box, tok) {
  box.innerHTML = `<div class="empty">加载中…</div>`;
  const mk = await api("/api/marks");
  if (!live(box, tok, reviewToken)) return;
  const marks = mk.items || [];
  if (!marks.length) {
    box.innerHTML = `<div class="empty">暂无收藏</div>`;
    return;
  }
  box.innerHTML = marks.map(m => `
    <div class="item">
      <b>${esc(m.title)}</b>
      <div class="meta">${esc(m.kaodian || m.module || "")}</div>
      <div class="row"><button class="btn m-one" data-id="${m.id}">看题</button></div>
    </div>`).join("");
  $$(".m-one").forEach(b => b.onclick = () =>
    runPaper([+b.dataset.id], { title: "收藏题" }));
}

/* ---------- 辨析卡 ---------- */

let cardTab = "today";
let cardToken = 0;

function shuffleCopy(arr) {
  const a = arr.slice();
  for (let i = a.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [a[i], a[j]] = [a[j], a[i]];
  }
  return a;
}

/* 翻转记忆运行器（今日到期 / 不会词本复用） */
function mRunFlip(box, tok, items) {
  if (!items.length) {
    box.innerHTML = `<div class="empty">该范围没有卡片</div>`; return;
  }
  let idx = 0, flipped = false;

  function show() {
    if (idx >= items.length) {
      box.innerHTML = `<div class="empty">本期卡片已全部完成</div>
        <button class="btn btn-block" id="cdBack">返回</button>`;
      $("#cdBack").onclick = () => renderCards();
      return;
    }
    flipped = false;
    const c = items[idx];
    box.innerHTML = `
      <div class="cd-progress">第 ${idx + 1} / ${items.length} 张 · ${esc(c.stage ? `第 ${c.stage} 轮` : "新卡")}</div>
      <div class="cd-card" id="cdCard">
        <div class="cd-meta">${esc([c.module, c.category, c.card_type].filter(Boolean).join(" · "))}</div>
        <div class="cd-stem">${esc(c.stem)}</div>
        <div class="cd-hint">点击卡片翻面看答案</div>
      </div>`;
    $("#cdCard").onclick = () => flip(c);
  }

  function flip(c) {
    if (flipped) return;
    flipped = true;
    box.innerHTML = `
      <div class="cd-progress">第 ${idx + 1} / ${items.length} 张</div>
      <div class="cd-card is-back">
        <div class="cd-meta">${esc([c.module, c.category, c.card_type].filter(Boolean).join(" · "))}</div>
        <div class="cd-stem">${esc(c.stem)}</div>
        <div class="cd-divider"></div>
        <div class="cd-answer">${esc(c.answer)}</div>
        ${c.analysis ? `<div class="cd-analysis">${esc(c.analysis)}</div>` : ""}
      </div>
      <div class="cd-rate">
        <button class="btn cd-rate-btn" data-l="0">不会</button>
        <button class="btn cd-rate-btn" data-l="1">模糊</button>
        <button class="btn btn-primary cd-rate-btn" data-l="2">认识</button>
      </div>`;
    $$(".cd-rate-btn").forEach(b => b.onclick = async () => {
      await api("/api/card-review", { card_id: c.id, level: +b.dataset.l });
      if (!live(box, tok, cardToken)) return;
      idx += 1;
      show();
    });
  }

  show();
}

/* 看词写意：自动评判——取释义部分（【例】之前），与用户默写做 bigram 重叠匹配 */
function judgeRecall(userText, refAnalysis) {
  const def = (refAnalysis || "").split("【例】")[0].trim();
  if (!def) return { correct: false, ratio: 0 };
  const norm = s => (s || "").replace(/[\s，。、；：！？""''（）《》【】\[\].,;:!?'"()<>]/g, "");
  const ref = norm(def), usr = norm(userText);
  if (!usr) return { correct: false, ratio: 0 };
  const bg = s => {
    const set = new Set();
    for (let i = 0; i < s.length - 1; i++) set.add(s[i] + s[i + 1]);
    return set;
  };
  const rBg = bg(ref), uBg = bg(usr);
  if (rBg.size === 0) return { correct: usr.includes(ref), ratio: usr.includes(ref) ? 1 : 0 };
  let shared = 0;
  rBg.forEach(b => { if (uBg.has(b)) shared++; });
  const ratio = shared / rBg.size;
  return { correct: ratio >= 0.25, ratio };
}

/* 看词写意运行器 */
function mRunRecall(box, tok, cards) {
  if (!cards.length) { box.innerHTML = `<div class="empty">该范围没有词语卡片</div>`; return; }
  let idx = 0, known = 0, vague = 0, unknown = 0;
  showCard();

  function showCard() {
    if (idx >= cards.length) {
      box.innerHTML = `
        <div class="card" style="text-align:center">
          <div style="font-size:calc(16px * var(--fs));font-weight:700;margin-bottom:12px">本组完成</div>
          <div class="cd-stat-grid">
            <div><b style="color:var(--green)">${known}</b><span>认识</span></div>
            <div><b style="color:var(--amber)">${vague}</b><span>模糊</span></div>
            <div><b style="color:var(--cinnabar)">${unknown}</b><span>不会</span></div>
          </div>
        </div>
        <button class="btn btn-primary btn-block" id="rcAgain">再来一组</button>
        <button class="btn btn-block" id="rcBack">返回</button>`;
      $("#rcAgain").onclick = () => mRunRecall(box, tok, shuffleCopy(cards));
      $("#rcBack").onclick = () => renderCards();
      return;
    }
    const c = cards[idx];
    box.innerHTML = `
      <div class="qz-prog">第 ${idx + 1} / ${cards.length} 张 · ${esc(c.category || "")}</div>
      <div class="cd-card">
        <div class="cd-meta">${esc([c.module, c.category].filter(Boolean).join(" · "))}</div>
        <div style="font-family:var(--serif);font-size:calc(26px * var(--fs));font-weight:700;letter-spacing:2px;text-align:center;margin:6px 0">${esc(c.stem)}</div>
        <div class="cd-hint">默写释义 / 侧重点 / 搭配对象</div>
        <textarea class="rc-area" id="rcArea" placeholder="先自己写，不许翻…"></textarea>
        <div class="cd-rate">
          <button class="btn cd-rate-btn" id="rcShow">显示辨析</button>
        </div>
        <div class="rc-answer" id="rcAns" hidden>
          <div id="rcJudge" class="rc-judge"></div>
          ${esc(c.analysis || c.answer || "")}
          <div class="cd-rate">
            <span style="color:var(--ink-3);font-size:calc(12px * var(--fs))">自评（可覆盖）：</span>
            <button class="btn cd-rate-btn" data-l="0">不会</button>
            <button class="btn cd-rate-btn" data-l="1">模糊</button>
            <button class="btn btn-primary cd-rate-btn" data-l="2">认识</button>
          </div>
        </div>
      </div>`;
    $("#rcShow").onclick = () => {
      $("#rcAns").hidden = false;
      const judge = judgeRecall($("#rcArea").value, c.analysis || c.answer || "");
      const pct = Math.round(judge.ratio * 100);
      $("#rcJudge").innerHTML = judge.correct
        ? `<span style="color:var(--green);font-weight:700">✔ 回答正确</span> <span style="color:var(--ink-3);font-size:calc(12px * var(--fs))">（匹配度 ${pct}%）</span>`
        : `<span style="color:var(--cinnabar);font-weight:700">✘ 回答错误</span> <span style="color:var(--ink-3);font-size:calc(12px * var(--fs))">（匹配度 ${pct}%）</span>`;
      $$("[data-l]", box).forEach(b => b.classList.remove("rc-lv-suggest"));
      const sb = box.querySelector(`[data-l="${judge.correct ? 2 : 0}"]`);
      if (sb) sb.classList.add("rc-lv-suggest");
      $("#rcArea").focus();
    };
    $$("[data-l]", box).forEach(b => b.onclick = async () => {
      const lv = +b.dataset.l;
      if (lv === 2) known++; else if (lv === 1) vague++; else unknown++;
      await api("/api/card-review", { card_id: c.id, level: lv });
      if (!live(box, tok, cardToken)) return;
      idx++; showCard();
    });
  }
}

/* 看义选词运行器 */
function mRunQuiz(box, tok, cards, pool) {
  if (!cards.length) { box.innerHTML = `<div class="empty">该范围没有词语卡片</div>`; return; }
  let idx = 0, okN = 0, noN = 0;
  const poolWords = pool.filter(x => x.stem && x.stem.length >= 2);
  showQ();

  function maskWord(text, word) {
    if (!word) return text;
    return text.split(word).join("＿".repeat(Math.min(word.length, 4)));
    }

  function showQ() {
    if (idx >= cards.length) {
      const rate = Math.round(okN / (okN + noN) * 100);
      box.innerHTML = `
        <div class="card" style="text-align:center">
          <div style="font-size:calc(16px * var(--fs));font-weight:700;margin-bottom:12px">本组完成</div>
          <div class="cd-stat-grid">
            <div><b style="color:var(--green)">${okN}</b><span>答对</span></div>
            <div><b style="color:var(--cinnabar)">${noN}</b><span>答错</span></div>
            <div><b style="color:var(--amber)">${rate}%</b><span>正确率</span></div>
          </div>
        </div>
        <button class="btn btn-primary btn-block" id="qzAgain">再来一组</button>
        <button class="btn btn-block" id="qzBack">返回</button>`;
      $("#qzAgain").onclick = () => mRunQuiz(box, tok, shuffleCopy(cards), pool);
      $("#qzBack").onclick = () => renderCards();
      return;
    }
    const c = cards[idx];
    const sameLen = shuffleCopy(
      poolWords.filter(x => x.id !== c.id && x.stem.length === c.stem.length));
    let distract = sameLen.slice(0, 3);
    if (distract.length < 3) {
      const rest = shuffleCopy(
        poolWords.filter(x => x.id !== c.id && !distract.includes(x)));
      distract = distract.concat(rest.slice(0, 3 - distract.length));
    }
    const opts = shuffleCopy([c, ...distract]);
    let stem = (c.analysis || "").split("【例】")[0].trim() || c.analysis || "";
    stem = maskWord(stem, c.stem);
    box.innerHTML = `
      <div class="qz-prog">第 ${idx + 1} / ${cards.length} 题 · ${esc(c.category || "")}</div>
      <div class="qz-stem">${esc(stem)}</div>
      <div id="qzOpts">
        ${opts.map(o => `<button class="qz-opt" data-id="${o.id}">${esc(o.stem)}</button>`).join("")}
      </div>
      <div id="qzExpWrap" hidden>
        <div id="qzExp" class="qz-exp"></div>
        <button class="btn btn-primary btn-block" id="qzNext">下一题</button>
      </div>`;
    $$(".qz-opt", box).forEach(btn => {
      btn.onclick = async () => {
        $$(".qz-opt", box).forEach(b => {
          b.disabled = true;
          if (b.dataset.id === c.id) b.classList.add("right");
        });
        const correct = btn.dataset.id === c.id;
        if (correct) okN++; else { btn.classList.add("wrong"); noN++; }
        await api("/api/card-review", { card_id: c.id, level: correct ? 2 : 0 });
        if (!live(box, tok, cardToken)) return;
        $("#qzExp").innerHTML =
          `${correct ? "✔ 回答正确" : "✘ 回答错误"} · 正解 ${esc(c.stem)}\n${c.analysis || ""}`;
        $("#qzExpWrap").hidden = false;
        $("#qzNext").textContent = idx === cards.length - 1 ? "完成" : "下一题";
        $("#qzNext").onclick = () => { idx++; showQ(); };
      };
    });
  }
}

async function renderCards() {
  if (PENDING_CARDS_DUE) { PENDING_CARDS_DUE = false; cardTab = "today"; }
  const tok = ++cardToken;
  // 首次进入：自动同步内置卡库（全量重建，清理已删除的旧卡）
  try {
    await api("/api/cards/import", {});
    if (tok !== cardToken) return;
  } catch (e) {}
  if (tok !== cardToken) return;
  view.innerHTML = `
    <div class="tab-strip">
      <div class="tab-chip ${cardTab === "today" ? "on" : ""}" data-t="today">今日到期</div>
      <div class="tab-chip ${cardTab === "library" ? "on" : ""}" data-t="library">卡片库</div>
      <div class="tab-chip ${cardTab === "recall" ? "on" : ""}" data-t="recall">看词写意</div>
      <div class="tab-chip ${cardTab === "quiz" ? "on" : ""}" data-t="quiz">看义选词</div>
      <div class="tab-chip ${cardTab === "weak" ? "on" : ""}" data-t="weak">不会词本</div>
      <div class="tab-chip ${cardTab === "progress" ? "on" : ""}" data-t="progress">学习进度</div>
    </div>
    <div id="cardBody"></div>`;
  $$(".tab-chip").forEach(c => c.onclick = () => {
    cardTab = c.dataset.t;
    renderCards();
  });
  const box = $("#cardBody");
  if (cardTab === "today") drawDueCards(box, tok);
  else if (cardTab === "library") drawCardLibrary(box, tok);
  else if (cardTab === "recall") drawRecall(box, tok);
  else if (cardTab === "quiz") drawQuiz(box, tok);
  else if (cardTab === "weak") drawWeak(box, tok);
  else drawCardProgress(box, tok);
}

/* 今日到期卡片：翻面 → 评分 */
async function drawDueCards(box, tok) {
  box.innerHTML = `<div class="empty">加载中…</div>`;
  const r = await api("/api/due-cards");
  if (!live(box, tok, cardToken)) return;
  const items = r.items || [];
  if (!items.length) {
    box.innerHTML = `<div class="empty">没有到期的卡片<br>去「卡片库」浏览全部卡片</div>`;
    return;
  }
  mRunFlip(box, tok, items);
}

/* 卡片库：筛选 + 搜索 + 逐卡翻看 */
async function drawCardLibrary(box, tok) {
  box.innerHTML = `<div class="empty">加载中…</div>`;
  const facets = await api("/api/cards/facets");
  if (!live(box, tok, cardToken)) return;
  const all = await api("/api/cards");
  if (!live(box, tok, cardToken)) return;
  let allCards = all.items || [];
  let cards = allCards;
  const filters = { card_type: "", category: "", module: "", q: "" };

  function selectRow(key, label) {
    const opts = facets[key + "s"] || [];
    return `<div class="cd-filter-line"><span>${label}</span>
      <select data-k="${key}">
        <option value="">全部</option>
        ${opts.map(o => `<option value="${esc(o.k)}">${esc(o.k)}（${o.c}）</option>`).join("")}
      </select></div>`;
  }

  function applyFilters() {
    cards = allCards.filter(c =>
      (!filters.card_type || c.card_type === filters.card_type) &&
      (!filters.module || c.module === filters.module) &&
      (!filters.category || c.category === filters.category) &&
      (!filters.q || (c.stem + " " + c.analysis + " " + c.answer).includes(filters.q))
    );
    render();
  }

  const metaOf = c => esc([c.module, c.category, c.card_type]
    .filter(Boolean).join(" · "));
  const flipCard = c => `
    <div class="flip-card" data-id="${esc(c.id)}">
      <div class="flip-inner">
        <div class="flip-front">
          <div class="cd-meta">${metaOf(c)}</div>
          <div class="cd-stem-mini">${esc(c.stem)}</div>
          <div class="flip-hint">点击翻面看释义</div>
        </div>
        <div class="flip-back">
          <div class="cd-meta">${metaOf(c)}</div>
          <div class="cd-answer">${esc(c.answer)}</div>
          ${c.analysis ? `<div class="cd-analysis">${esc(c.analysis)}</div>` : ""}
          <div class="cd-rate">
            <button class="btn cd-rate-btn" data-l="0">不会</button>
            <button class="btn cd-rate-btn" data-l="1">模糊</button>
            <button class="btn btn-primary cd-rate-btn" data-l="2">认识</button>
          </div>
          <div class="flip-hint">评分后自动翻回</div>
        </div>
      </div>
    </div>`;

  function render() {
    box.innerHTML = `
      <div class="card cd-filters">
        ${selectRow("card_type", "类型")}
        ${selectRow("module", "模块")}
        ${selectRow("category", "分类")}
        <div class="cd-search" style="margin-top:8px">
          <input type="text" id="cardSearch" placeholder="搜索词语/成语/释义…" value="${esc(filters.q || "")}"
            style="width:100%;padding:8px 10px;border:1px solid var(--line,#ddd);border-radius:6px;font-size:calc(13px * var(--fs));background:var(--card,#fff);color:var(--ink,#333)">
        </div>
      </div>
      <div class="cd-count">共 ${allCards.length} 张 · 抽卡翻面，看释义评分</div>
      <div id="cdList">
        ${cards.map(flipCard).join("") || `<div class="empty">没有符合条件的卡片</div>`}
      </div>`;
    $$(".cd-filters select").forEach(s => s.onchange = async () => {
      filters[s.dataset.k] = s.value;
      applyFilters();
    });
    const inp = $("#cardSearch");
    if (inp) {
      let debH;
      inp.oninput = () => {
        clearTimeout(debH);
        debH = setTimeout(() => { filters.q = inp.value.trim(); applyFilters(); }, 300);
      };
    }
    $$(".flip-card").forEach(bindFlip);
  }

  function bindFlip(cardEl) {
    cardEl.addEventListener("click", e => {
      if (e.target.closest(".cd-rate-btn")) return;
      cardEl.classList.toggle("on");
    });
    cardEl.querySelectorAll(".cd-rate-btn").forEach(b =>
      b.addEventListener("click", async () => {
        const c = cards.find(x => String(x.id) === cardEl.dataset.id);
        await api("/api/card-review", { card_id: c.id, level: +b.dataset.l });
        if (!live(box, tok, cardToken)) return;
        Snd.pop();
        cardEl.classList.remove("on");
        toast("已记录评分");
      }));
  }

  applyFilters();
}

/* 看词写意：配置 → 看词默写 → 对照辨析自评 */
async function drawRecall(box, tok) {
  box.innerHTML = `<div class="empty">加载中…</div>`;
  const facets = await api("/api/cards/facets");
  if (!live(box, tok, cardToken)) return;
  const cats = facets.categorys || [];
  box.innerHTML = `
    <div class="card qz-cfg">
      <div class="qz-prog">看词默写释义，再对照原书辨析自评；模糊/不会自动安排复习</div>
      <select id="rcCat">
        <option value="">全部分类</option>
        ${cats.map(c => `<option value="${esc(c.k)}">${esc(c.k)}（${c.c}）</option>`).join("")}
      </select>
      <select id="rcN">
        <option>10</option><option selected>20</option><option>30</option>
      </select>
      <button class="btn btn-primary btn-block" id="rcStart">开始默写</button>
    </div>`;
  $("#rcStart").onclick = async () => {
    const cat = $("#rcCat").value;
    const n = +$("#rcN").value;
    const all = await api(
      `/api/cards?card_type=word_card${cat ? "&category=" + encodeURIComponent(cat) : ""}`);
    if (!live(box, tok, cardToken)) return;
    mRunRecall(box, tok, shuffleCopy(all.items || []).slice(0, n));
  };
}

/* 看义选词测验：配置 → 逐题作答（借鉴词语辨析自测） */
async function drawQuiz(box, tok) {
  box.innerHTML = `<div class="empty">加载中…</div>`;
  const facets = await api("/api/cards/facets");
  if (!live(box, tok, cardToken)) return;
  const cats = facets.categorys || [];
  box.innerHTML = `
    <div class="card qz-cfg">
      <div class="qz-prog">看辨析要点，选出对应词语；答错自动按艾宾浩斯安排复习</div>
      <select id="qzCat">
        <option value="">全部分类</option>
        ${cats.map(c => `<option value="${esc(c.k)}">${esc(c.k)}（${c.c}）</option>`).join("")}
      </select>
      <select id="qzN">
        <option>10</option><option selected>20</option><option>30</option>
      </select>
      <button class="btn btn-primary btn-block" id="qzStart">开始测验</button>
    </div>`;
  $("#qzStart").onclick = async () => {
    const cat = $("#qzCat").value;
    const n = +$("#qzN").value;
    const [all, poolRes] = await Promise.all([
      api(`/api/cards?card_type=word_card${cat ? "&category=" + encodeURIComponent(cat) : ""}`),
      api(`/api/cards?card_type=word_card`),
    ]);
    if (!live(box, tok, cardToken)) return;
    const cards = shuffleCopy(all.items || []).slice(0, n);
    mRunQuiz(box, tok, cards, poolRes.items || []);
  };
}

/* 不会词本：不会/模糊记录 + 专项练习 */
async function drawWeak(box, tok) {
  box.innerHTML = `<div class="empty">加载中…</div>`;
  const res = await api("/api/cards/weak");
  if (!live(box, tok, cardToken)) return;
  const items = res.items || [];
  const unknown = items.filter(c => c.weak_level === 0);
  const vague = items.filter(c => c.weak_level === 1);
  if (!items.length) {
    box.innerHTML = `<div class="empty">不会词本还是空的<br>刷卡时把拿不准的词标「不会」或「模糊」，就会自动记在这里，并按艾宾浩斯安排复习</div>
      <button class="btn btn-primary btn-block" id="wkBack">返回</button>`;
    $("#wkBack").onclick = () => renderCards();
    return;
  }
  const when = ts => {
    const d = new Date(ts * 1000);
    return `${d.getMonth() + 1}月${d.getDate()}日`;
  };
  box.innerHTML = `
    <div class="card">
      <div class="cd-stat-grid">
        <div><b style="color:var(--cinnabar)">${unknown.length}</b><span>不会</span></div>
        <div><b style="color:var(--amber)">${vague.length}</b><span>模糊</span></div>
      </div>
      <div class="cd-rate" style="margin-top:12px">
        <button class="btn cd-rate-btn" id="wkFlip">翻转记忆</button>
        <button class="btn cd-rate-btn" id="wkRecall">看词写意</button>
        <button class="btn cd-rate-btn" id="wkQuiz">看义选词</button>
      </div>
    </div>
    <div class="cd-count">自评「不会 / 模糊」记录 · 不会在前</div>
    ${items.map(c => `
      <details class="card wk-item">
        <summary style="display:flex;align-items:center;gap:8px;list-style:none">
          <span style="font-family:var(--serif);font-size:calc(18px * var(--fs));font-weight:700;flex:1">${esc(c.stem)}</span>
          <span style="font-size:calc(12px * var(--fs));padding:2px 8px;border-radius:10px;color:#fff;background:${c.weak_level === 0 ? "var(--cinnabar)" : "var(--amber)"}">${c.weak_level === 0 ? "不会" : "模糊"}</span>
        </summary>
        <div style="font-size:calc(12px * var(--fs));color:var(--ink-3,#888);margin:6px 0">${esc(c.category || "")} · ${when(c.reviewed_at)}${c.miss_count > 1 ? ` · 不会×${c.miss_count}` : ""}</div>
        <div class="cd-analysis">${esc(c.analysis || c.answer || "")}</div>
      </details>`).join("")}`;
  const weakItems = shuffleCopy(items);
  $("#wkFlip").onclick = () => mRunFlip(box, tok, weakItems);
  $("#wkRecall").onclick = () => mRunRecall(box, tok, weakItems);
  $("#wkQuiz").onclick = async () => {
    const allRes = await api(`/api/cards?card_type=word_card`);
    if (!live(box, tok, cardToken)) return;
    mRunQuiz(box, tok, weakItems, allRes.items || []);
  };
}

/* 学习进度 */
async function drawCardProgress(box, tok) {
  box.innerHTML = `<div class="empty">加载中…</div>`;
  const p = await api("/api/cards/progress");
  if (!live(box, tok, cardToken)) return;
  const pct = p.total ? Math.round(p.learned / p.total * 100) : 0;
  box.innerHTML = `
    <div class="card">
      <div class="cd-stat-grid">
        <div><b>${p.total}</b><span>卡片总数</span></div>
        <div><b>${p.learned}</b><span>已学</span></div>
        <div><b>${p.due}</b><span>待复习</span></div>
        <div><b>${p.mastered}</b><span>已掌握</span></div>
      </div>
      <div class="cd-big-track"><span style="width:${pct}%"></span></div>
      <div class="meta" style="text-align:center;margin-top:6px">已学覆盖率 ${pct}%</div>
    </div>
    <button class="btn btn-block" id="cdImport">重新导入内置卡库</button>
    <div class="empty" id="cdImportMsg" hidden></div>`;
  $("#cdImport").onclick = async () => {
    const r = await api("/api/cards/import", {});
    if (!live(box, tok, cardToken)) return;
    $("#cdImportMsg").hidden = false;
    $("#cdImportMsg").textContent = r.ok
      ? `导入完成：新增 ${r.added} 张，共 ${r.total} 张`
      : `导入失败：${r.error || ""}`;
  };
}


/* ---------- 搜题 ---------- */

/* L-4 跨页互链：速查页「去练同类题」把筛选条件放这里，检索页进入时消费一次。
   用模块级变量而不是 URL 参数，是因为移动端 hash 路由只切 #/search，不带 query。 */
let NOTE_DRILL = null;

async function renderSearch() {
  if (!mFacetsCache) mFacetsCache = await api("/api/facets");
  const f = mFacetsCache;
  const st = { q: "", module: "", daclass: "", region: "", year: "", page: 1 };
  const opts = arr => `<option value="">全部</option>` +
    arr.map(x => `<option>${esc(x)}</option>`).join("");

  view.innerHTML = `
    <div class="card" id="srCard">
      <div class="sr-row">
        <input id="srQ" class="m-input" placeholder="搜题干/考点，如：增长量、黑白块"/>
        <button class="btn btn-primary" id="srGo">搜索</button>
      </div>
      <div class="sr-filters">
        <select id="srModule" class="m-select">${opts(f.modules)}</select>
        <select id="srDaclass" class="m-select">${opts(f.daclass)}</select>
        <select id="srRegion" class="m-select">${opts(f.regions)}</select>
        <select id="srYear" class="m-select">${opts(f.years)}</select>
      </div>
      ${SearchHistory.html()}
    </div>
    <div class="sr-count muted" id="srCount" aria-live="polite"></div>
    <div id="srList"></div>
    <div id="srPager"></div>`;

  let reqSeq = 0;
  const doSearch = async (page = 1) => {
    st.page = page;
    const seq = ++reqSeq;
    const startedAt = Date.now();
    $("#srCount").textContent = "正在检索…";
    const res = await api("/api/search", { ...st, page, page_size: 20 });
    if (seq !== reqSeq) return;  // 已被更新的搜索取代（防竞态覆盖）
    $("#srCount").textContent = `找到 ${res.total} 条结果`;
    // G6 搜题历史：仅有结果时记录关键词（startedAt 用于排除「清空前发出的搜索」）
    if (res.total > 0 && st.q) recordSearchHistory(st.q, startedAt);
    const ids = res.items.map(it => it.id);
    $("#srList").innerHTML = res.items.length
      ? res.items.map(it => `
        <button type="button" class="sr-item" data-id="${it.id}">
          <span class="sr-kind">${esc(it.kind || "文档")}</span>
          <span class="sr-main">
            <span class="sr-title">${esc(it.title)}${it.reserved ? ` <span class="tag" style="color:var(--cinnabar)">留卷保护</span>` : ""}</span>
            <span class="sr-sub">${esc([it.kaodian, it.region + " " + it.year, it.qid].filter(Boolean).join(" · "))}</span>
          </span>
          <span class="sr-open-hint">练习</span>
        </button>`).join("")
      : `<div class="empty">没有符合条件的结果</div>`;
    $$("#srList .sr-item").forEach(el => {
      const pos = ids.indexOf(+el.dataset.id);
      el.onclick = () => {
        const item = res.items.find(x => +x.id === +el.dataset.id);
        if (item && item.reserved && !confirm("该题属于留卷保护范围，继续练习可能提前接触留卷内容。仍要练习吗？")) return;
        runPaper(ids.slice(pos >= 0 ? pos : 0));
      };
    });
    const pages = Math.ceil(res.total / 20);
    $("#srPager").innerHTML = pages > 1
      ? `<div class="m-pager">
           <button class="btn btn-sm" id="srPrev" ${page <= 1 ? "disabled" : ""}>上一页</button>
           <span>${page} / ${pages}</span>
           <button class="btn btn-sm" id="srNext" ${page >= pages ? "disabled" : ""}>下一页</button>
         </div>` : "";
    if ($("#srPrev")) $("#srPrev").onclick = () => doSearch(page - 1);
    if ($("#srNext")) $("#srNext").onclick = () => doSearch(page + 1);
  };

  // G6 搜题历史：记录 + 就地刷新标签行
  const recordSearchHistory = (q, startedAt = 0) => {
    if (!SearchHistory.add(q, startedAt)) return;
    const card = $("#srCard");
    if (!card) return;
    const old = $("#shWrap");
    if (old) old.remove();
    card.insertAdjacentHTML("beforeend", SearchHistory.html());
    bindHistory();
  };
  const bindHistory = () => SearchHistory.bind(q => {
    st.q = q;
    const inp = $("#srQ");
    if (inp) inp.value = q;
    $("#srGo").click();
  });
  bindHistory();

  $("#srGo").onclick = () => {
    st.q = $("#srQ").value.trim();
    st.module = $("#srModule").value;
    st.daclass = $("#srDaclass").value;
    st.region = $("#srRegion").value;
    st.year = $("#srYear").value;
    doSearch(1);
  };
  $("#srQ").addEventListener("keydown", e => {
    if (e.key === "Enter") $("#srGo").click();
  });
  // L-4 消费速查页带来的筛选种子（只生效一次，避免再进检索页时反复套用）
  if (NOTE_DRILL) {
    Object.assign(st, NOTE_DRILL);
    NOTE_DRILL = null;
    if ($("#srQ")) $("#srQ").value = st.q || "";
    if ($("#srModule")) $("#srModule").value = st.module || "";
  }
  await doSearch(1);
}

/* ---------- 我的题库（本账号导入的私有题目） ---------- */

async function renderMyDocs() {
  let all = [];
  try {
    all = (await api("/api/my-documents")).items || [];
  } catch (e) {
    view.innerHTML = `<div class="card">加载失败：${esc(e.message)}</div>`;
    return;
  }
  view.innerHTML = `
    <div class="card">
      <input id="mdQ" class="m-input" placeholder="搜题干 / 考点，如：增长量"/>
      <div class="sr-count muted" id="mdCount"></div>
      <p class="muted" style="margin:8px 0 0">这里是你导入的私有题目，只存在本机本账号；共享题库不受影响。</p>
    </div>
    <div id="mdList"></div>`;

  const render = () => {
    const kw = ($("#mdQ").value || "").trim();
    const items = kw
      ? all.filter(it => `${it.stem}${it.kaodian}${it.module}`.includes(kw))
      : all;
    $("#mdCount").textContent =
      `共 ${all.length} 道导入题${kw ? ` · 命中 ${items.length}` : ""}`;
    $("#mdList").innerHTML = items.length
      ? items.map(it => `
        <div class="sr-item" data-id="${it.id}">
          <span class="sr-kind">${esc(it.module || "导入")}</span>
          <div class="sr-main">
            <div class="sr-title"><button type="button" class="sr-title-btn" data-open="${it.id}">${esc((it.stem || it.title || "").slice(0, 60))}</button></div>
            <div class="sr-sub">${esc([it.kaodian, it.region + " " + it.year, it.qid]
              .filter(Boolean).join(" · "))} · ${it.options} 个选项</div>
          </div>
          <button class="btn btn-sm" data-del="${it.id}">删除</button>
        </div>`).join("")
      : `<div class="card"><div class="empty">${all.length
          ? "没有匹配的题目" : "还没有导入过题目，去「导入」添加吧"}</div></div>`;

    // 点击题目 → 进入练习
    $$("#mdList .sr-item").forEach(el => {
      el.onclick = e => {
        if (e.target.dataset.del) return;
        runPaper([+el.dataset.id]);
      };
    });
    // A11Y-01：整行含「删除」子按钮，不能把行改成 button（嵌套按钮非法），
    // 改由标题内的原生 button 承担键盘激活；鼠标点整行行为保持不变。
    $$("#mdList .sr-title-btn").forEach(b => {
      b.onclick = e => { e.stopPropagation(); runPaper([+b.dataset.open]); };
    });
    // 删除：两步确认（不依赖 WebView 的 confirm 对话框）
    $$("#mdList [data-del]").forEach(btn => {
      btn.onclick = async e => {
        e.stopPropagation();
        const id = +btn.dataset.del;
        if (!btn.dataset.armed) {
          btn.dataset.armed = "1";
          btn.textContent = "确认删除";
          safeTimeout(() => {
            if (btn.isConnected) { delete btn.dataset.armed; btn.textContent = "删除"; }
          }, 3000);
          return;
        }
        try {
          const r = await fetch(`/api/my-documents/${id}`, { method: "DELETE" });
          if (!r.ok) {
            let msg = String(r.status);
            try { msg = (await r.json()).detail || msg; } catch (e2) {}
            throw new Error(msg);
          }
          all = all.filter(x => x.id !== id);
          toast("已删除");
          render();
        } catch (e2) {
          toast("删除失败：" + e2.message);
        }
      };
    });
  };

  let t = null;
  $("#mdQ").oninput = () => {
    clearTimeout(t);
    t = safeTimeout(render, 200);
  };
  render();
}

/* ---------- 知识掌握度图谱（功能 1.4） ---------- */

const M_LEVEL_COLOR = { green: "var(--green)", amber: "var(--amber)", red: "var(--cinnabar)" };
const M_LEVEL_LABEL = { green: "已掌握", amber: "待巩固", red: "薄弱/未练" };

/* 掌握度图谱：题库上万条考点（99%+ 从未练过），全量渲染会产出 56 万字符 DOM、
   首屏 4 秒以上。改为服务端分页 + 「只看已练」，默认每页 60 条。 */
const MST_PAGE = 60;

async function renderMastery() {
  const st = { module: "", onlyPracticed: false, limit: MST_PAGE };
  let mods = [];
  try {
    const f = await api("/api/facets");
    mods = (f.modules || []).filter(m => m && m !== "未分类");
  } catch (e) {
    view.innerHTML = `<div class="card">加载失败：${esc(e.message)}</div>`;
    return;
  }

  const draw = async () => {
    let d;
    try {
      d = await api(`/api/mastery?module=${encodeURIComponent(st.module)}`
        + `&only_practiced=${st.onlyPracticed ? 1 : 0}&limit=${st.limit}`);
    } catch (e) {
      toast("加载失败：" + e.message);
      return;
    }
    const list = d.items || [];
    const rest = Math.max(0, (d.total || 0) - list.length);
    // 分档计数取后端按"筛选后全量"统计的值（不是当页），避免图例随翻页跳动
    const cnt = d.levels || { green: 0, amber: 0, red: 0 };
    // 已离开掌握度页（切到别的路由）时 #mstBody 已不存在 —— 丢弃过期结果。
    // 否则响应回来会抛 "Cannot set properties of null (setting 'innerHTML')"，
    // 与搜索页 `if (!$("#rcount")) return;` 是同一类守卫（E2E 全路由扫描抓到）。
    const body = $("#mstBody");
    if (!body) return;
    body.innerHTML = `
      <div class="card">
        <div class="chips" id="mstMods">
          <span class="chip ${st.module === "" ? "on" : ""}" data-m="">全部</span>
          ${mods.map(m => `<span class="chip ${st.module === m ? "on" : ""}" data-m="${esc(m)}">${esc(m)}</span>`).join("")}
        </div>
        <div class="chips" id="mstScope" style="margin-top:8px">
          <span class="chip ${st.onlyPracticed ? "" : "on"}" data-only="0">全部考点</span>
          <span class="chip ${st.onlyPracticed ? "on" : ""}" data-only="1">只看已练</span>
        </div>
        <div style="display:flex;gap:14px;margin-top:10px;font-size:calc(12.5px * var(--fs));flex-wrap:wrap">
          <span><b style="color:${M_LEVEL_COLOR.green}">●</b> 已掌握 ${cnt.green || 0}</span>
          <span><b style="color:${M_LEVEL_COLOR.amber}">●</b> 待巩固 ${cnt.amber || 0}</span>
          <span><b style="color:${M_LEVEL_COLOR.red}">●</b> 薄弱/未练 ${cnt.red || 0}</span>
        </div>
        <div class="muted" style="font-size:calc(12px * var(--fs));margin-top:6px">
          已练 ${d.practiced || 0} 个 · 当前筛选 ${d.total || 0} 个 · 显示 ${list.length} 个${rest ? `（还有 ${rest} 个）` : ""}
        </div>
      </div>
      ${list.length ? list.map(it => `
        <button type="button" class="kd-row mst-row" data-module="${esc(it.module)}" data-kaodian="${esc(it.kaodian)}"
             style="cursor:pointer;align-items:center">
          <span class="kn" style="flex:1;min-width:0">
            <span style="color:${M_LEVEL_COLOR[it.level]}">●</span>
            ${esc(it.kaodian)}
            <span class="muted" style="font-size:calc(11.5px * var(--fs));display:block">${esc(it.module)} · 题库 ${it.total} 题</span>
          </span>
          <span style="text-align:right;font-size:calc(12.5px * var(--fs))">
            ${it.rate === null ? '<span class="muted">未练</span>' : `<b>${it.rate}%</b>`}
            <span class="muted" style="display:block">${M_LEVEL_LABEL[it.level]} · 掌握 ${it.mastery.toFixed(2)}</span>
          </span>
        </button>`).join("") + (rest ? `<button class="btn btn-block" id="mstMore" style="margin-top:12px">显示更多（还有 ${rest} 个）</button>` : "")
        : `<div class="card"><div class="empty">${
            st.onlyPracticed ? "还没有练过的考点，先去题库做几道题吧" : "暂无考点数据，先去题库做几道题吧"
          }</div></div>`}`;
    $$("#mstMods .chip").forEach(c => c.onclick = () => {
      st.module = c.dataset.m; st.limit = MST_PAGE; draw();
    });
    $$("#mstScope .chip").forEach(c => c.onclick = () => {
      st.onlyPracticed = c.dataset.only === "1"; st.limit = MST_PAGE; draw();
    });
    const more = $("#mstMore");
    if (more) more.onclick = () => { st.limit += MST_PAGE * 2; draw(); };
    $$(".mst-row").forEach(row => row.onclick = async () => {
      const r = await api("/api/paper", {
        module: row.dataset.module, kaodian: row.dataset.kaodian, n: 10,
      });
      if (!r.ids.length) return toast("该考点暂无可用真题");
      runPaper(r.ids, { title: `${row.dataset.kaodian} 专项` });
    });
  };

  view.innerHTML = `
    <div class="page-head">
      <h2>掌握度图谱</h2>
      <p class="muted">按考点聚合 · 练过的排前面（最弱的最先）· 点任一行直接开练</p>
    </div>
    <div id="mstBody"></div>`;
  draw();
}

/* ---------- 导入题库 ---------- */

async function renderImport() {
  const MODULES = ["常识判断", "言语理解", "数量关系", "判断推理", "资料分析", "综合分析"];
  const st = { tab: "json", items: [] };
  const bank = await api("/api/update/current").catch(() => null);

  view.innerHTML = `
    <div class="card">
      <h3>题库更新</h3>
      <div class="kd-row"><span class="kn">当前题库</span>
        <span>${bank ? `v${bank.version} · ${bank.docs} 题` : "读取失败"}</span></div>
      <p class="muted">选择题库更新包（goshor-update-vN.zip），校验通过后自动替换题库，
        重启 App 生效；旧库自动留档，答题记录不受影响。</p>
      <button class="btn btn-primary btn-block" id="updPick">选择题库更新包</button>
      <input type="file" id="updFile" accept=".zip,application/zip" hidden/>
      <div class="set-status" id="updStatus"></div>
    </div>
    <div class="card">
      <div class="chips" style="margin-bottom:12px">
        <span class="chip on" data-tab="json">JSON 题库</span>
        <span class="chip" data-tab="web">网页 / 文本真题</span>
      </div>
      <div id="tabJson">
        <p class="muted">粘贴 JSON 数组，字段：stem / options / answer / analysis（可空）/ module / kaodian / year / exam（可空）</p>
        <textarea id="jsonText" class="m-area" rows="9"
          placeholder='[{"stem":"……","options":["A. …","B. …","C. …","D. …"],"answer":"B","module":"言语理解"}]'></textarea>
        <div class="sr-jsonline">
          <input type="file" id="jsonFile" accept=".json,.txt"/>
          <button class="btn btn-primary" id="jsonPreview">解析预览</button>
        </div>
      </div>
      <div id="tabWeb" hidden>
        <p class="muted">粘贴真题网页地址，或直接粘贴网页文字，由 AI 抽取结构化题目</p>
        <p class="muted" style="color:var(--amber)">${UiIcon.html("bulb", 14)}手机网络受限时，网址可能抓取失败——此时请直接在浏览器里打开该网页，
          长按全选复制正文，粘贴到下面的文本框再抽取，效果相同。</p>
        <input id="webUrl" class="m-input" placeholder="https://…（留空则用粘贴文本）"/>
        <textarea id="webText" class="m-area" rows="7" style="margin-top:8px"
          placeholder="或直接粘贴网页文字（含题干、选项、答案）……"></textarea>
        <button class="btn btn-primary btn-block" id="webPreview" style="margin-top:8px">AI 抽取预览</button>
      </div>
      <div class="sr-defaults">
        <span>默认模块
          <select id="impModule" class="m-select"><option value="">（按题目自带）</option>
            ${MODULES.map(m => `<option>${m}</option>`).join("")}</select></span>
        <span>年份 <input id="impYear" class="m-input" placeholder="如 2025"/></span>
        <span>试卷 <input id="impExam" class="m-input" placeholder="如 国考副省级"/></span>
        <span>地区 <input id="impRegion" class="m-input" placeholder="如 国家"/></span>
      </div>
    </div>
    <div id="impPreview"></div>`;

  const defaults = () => ({
    module: $("#impModule").value,
    year: $("#impYear").value.trim(),
    exam: $("#impExam").value.trim(),
    region: $("#impRegion").value.trim(),
  });

  $$(".chips .chip").forEach(c => c.onclick = () => {
    $$(".chips .chip").forEach(x => x.classList.toggle("on", x === c));
    st.tab = c.dataset.tab;
    $("#tabJson").hidden = st.tab !== "json";
    $("#tabWeb").hidden = st.tab !== "web";
  });

  $("#jsonFile").onchange = async e => {
    const file = e.target.files[0];
    if (file) $("#jsonText").value = await file.text();
  };

  /* ---- 题库更新包：选 zip → 校验 → 备份旧库 → 替换 → 提示重启 ---- */
  $("#updPick").onclick = () => $("#updFile").click();
  $("#updFile").onchange = async e => {
    const file = e.target.files[0];
    if (!file) return;
    const el = $("#updStatus");
    el.classList.remove("ok", "err");
    el.textContent = "正在校验更新包…";
    try {
      const bytes = new Uint8Array(await file.arrayBuffer());
      let bin = "";
      for (let i = 0; i < bytes.length; i += 0x8000) {
        bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
      }
      const r = await api("/api/update/apply",
                          { data_b64: btoa(bin) });
      if (!r.ok) {
        el.textContent = "更新失败：" + r.error;
        el.classList.add("err");
        return;
      }
      el.textContent = `✅ 更新成功：v${r.version}（${r.docs} 题）` +
        (r.images ? `，新增图片 ${r.images} 张` : "") +
        "，重启 App 后生效";
      el.classList.add("ok");
    } catch (e2) {
      el.textContent = "更新失败：" + e2.message;
      el.classList.add("err");
    }
  };

  const showPreview = res => {
    const el = $("#impPreview");
    st.items = res.items || [];
    const rows = res.rows || [];
    if (!st.items.length && !rows.length) {
      const msg = res.error || "未识别到题目";
      el.innerHTML = `<div class="card"><div class="empty" style="color:var(--cinnabar)">${esc(msg)}</div></div>`;
      return;
    }
    const s = res.summary || {};
    const importable = s.import ?? st.items.length;
    const rowLabel = r => {
      if (r.action === "skip") return "重复 · 跳过";
      if (r.action === "block") {
        const first = (r.issues || [])[0]?.type;
        return ({ missing_answer: "缺答案 · 阻止", missing_material: "缺材料 · 阻止",
          missing_image: "缺配图 · 阻止" })[first] || "问题 · 阻止";
      }
      return r.cross_paper ? "跨卷复用 · 导入" : "可导入";
    };
    el.innerHTML = `
      <div class="card">
        <h3>识别到 ${res.count ?? st.items.length} 题 · 可导入 ${importable} 题</h3>
        <div class="muted" style="margin-bottom:8px">
          跳过重复 ${s.skip_duplicate ?? 0} · 跨卷复用 ${s.cross_paper ?? 0} ·
          缺答案 ${s.missing_answer ?? 0} · 缺材料 ${s.missing_material ?? 0} · 缺配图 ${s.missing_image ?? 0}
        </div>
        ${res.error ? `<div class="muted" style="color:var(--amber);border:1px solid var(--amber);border-radius:6px;padding:8px 10px;margin-bottom:8px">${esc(res.error)}</div>` : ""}
        ${rows.slice(0, 20).map(r => `
          <div class="imp-item">
            <b>${r.no || r.index}.</b> <span>${esc((r.stem || "").slice(0, 70))}${(r.stem || "").length > 70 ? "…" : ""}</span>
            <span class="imp-meta">${esc(r.module || "未分类")} · ${esc(rowLabel(r))}</span>
            ${r.reason ? `<div class="muted" style="margin-top:2px">${esc(r.reason)}</div>` : ""}
          </div>`).join("")}
        ${rows.length > 20 ? `<div class="muted">… 其余 ${rows.length - 20} 题省略预览</div>` : ""}
        ${res.errors && res.errors.length ? `<div class="muted" style="color:var(--amber)">${res.errors.slice(0, 3).map(esc).join("<br>")}</div>` : ""}
        <button class="btn btn-primary btn-block" id="impCommit" ${importable ? "" : "disabled"}>确认导入 ${importable} 题</button>
      </div>`;
    $("#impCommit").onclick = async () => {
      if (!importable) return;
      const btn = $("#impCommit");
      btn.disabled = true;
      btn.textContent = "导入中…";
      try {
        const r = await api("/api/import/commit",
                            { items: st.items, defaults: defaults() });
        if (!r.ok) {
          btn.disabled = false;
          btn.textContent = "重试导入";
          el.innerHTML = `<div class="card"><div class="empty" style="color:var(--cinnabar)">${esc(r.error)}</div></div>`;
          return;
        }
        clearStaticCaches();
        const skipNote = [
          r.duplicates ? `跳过重复 ${r.duplicates} 题` : "",
          r.cross_paper ? `跨卷复用 ${r.cross_paper} 题` : "",
          r.blocked ? `阻止导入 ${r.blocked} 题` : "",
          r.failed && r.failed.length ? `${r.failed.length} 题失败` : "",
        ].filter(Boolean).join("，");
        const skippedHtml = (r.skipped_items || []).slice(0, 5).map(x =>
          `<div class="muted">· ${esc(x.message || "")}</div>`).join("");
        el.innerHTML = `<div class="card"><div class="empty">
          ✅ 成功导入 ${r.saved} 题${skipNote ? `（${skipNote}）` : ""}，
          题库现有真题 ${r.total} 道。</div>
          ${skippedHtml ? `<div style="margin-bottom:8px">${skippedHtml}</div>` : ""}
          <a class="btn btn-primary btn-block" href="#/search">去搜题看看</a></div>`;
      } catch (e) {
        btn.disabled = false;
        btn.textContent = "重试导入";
        toast("导入失败：" + e.message);
      }
    };
  };

  $("#jsonPreview").onclick = async () => {
    const text = $("#jsonText").value.trim();
    if (!text) return toast("请先粘贴 JSON 或选择文件");
    showPreview(await api("/api/import/json/preview", { text, defaults: defaults() }));
  };
  $("#webPreview").onclick = async () => {
    const url = $("#webUrl").value.trim();
    const text = $("#webText").value.trim();
    if (!url && !text) return toast("请填网址或粘贴文本");
    const btn = $("#webPreview");
    btn.disabled = true;
    btn.textContent = "AI 抽取中（约 10~30 秒）…";
    try {
      showPreview(await api("/api/import/web/preview", { url, text, defaults: defaults() }));
    } catch (e) {
      // 降级提示：网址抓取失败时引导用户改用「粘贴正文」
      if (url && !text) {
        toast("网址抓取失败：" + e.message + "。请在浏览器打开该网页，复制正文后粘贴到下方文本框再试");
      } else {
        toast("抽取失败：" + e.message);
      }
    } finally {
      btn.disabled = false;
      btn.textContent = "AI 抽取预览";
    }
  };
}

/* ---------- 疑点复核工作台 ---------- */

async function renderDoubts(page = 1, status = "") {
  // 路由在无子路径时传的是空串（#/doubts → renderDoubts("")），直接拼进 URL 会
  // 变成 ?page= 被后端判为 422。这里归一成正整数。
  page = Math.max(1, parseInt(page, 10) || 1);
  const d = await api(`/api/doubts?page=${page}&status=${encodeURIComponent(status)}`);
  const c = d.counts || {};
  const totalPages = Math.max(1, Math.ceil(d.total / 30));
  const S_LABEL = { pending: "待复核", confirmed: "已确认", dismissed: "已驳回" };
  const S_COLOR = { pending: "var(--amber)", confirmed: "var(--cinnabar)", dismissed: "var(--green)" };

  view.innerHTML = `
    <div class="card">
      <div class="chips" style="margin-bottom:10px">
        <span class="chip ${status === "" ? "on" : ""}" data-s="">全部 ${d.total}</span>
        <span class="chip ${status === "pending" ? "on" : ""}" data-s="pending">待复核 ${c.pending || 0}</span>
        <span class="chip ${status === "confirmed" ? "on" : ""}" data-s="confirmed">已确认 ${c.confirmed || 0}</span>
        <span class="chip ${status === "dismissed" ? "on" : ""}" data-s="dismissed">已驳回 ${c.dismissed || 0}</span>
      </div>
      <button class="btn btn-block" id="syncBtn">⟳ 从清单同步</button>
      <div id="doubtList" style="margin-top:10px">
        ${d.items.map(it => `
          <div class="doubt-item">
            <div>
              <b style="color:${S_COLOR[it.status] || "var(--ink-3)"}">[${S_LABEL[it.status] || it.status}]</b>
              ${esc(it.qid)} · ${esc(it.region)} ${esc(it.year)}
              <div class="doubt-descr">${esc(it.descr)}</div>
              <div class="imp-meta">${esc(it.kaodian_path)}</div>
              ${it.ai_note ? `<div class="doubt-note">${md(it.ai_note)}</div>` : ""}
            </div>
            <div class="doubt-actions">
              <button class="btn btn-sm" data-ai="${esc(it.qid)}" ${it.doc_id ? "" : "disabled"}>AI 复核</button>
              ${it.status !== "confirmed" ? `<button class="btn btn-sm" data-ok="${esc(it.qid)}">确认问题</button>` : ""}
              ${it.status !== "dismissed" ? `<button class="btn btn-sm" data-no="${esc(it.qid)}">驳回</button>` : ""}
              ${it.status !== "pending" ? `<button class="btn btn-sm" data-reset="${esc(it.qid)}">重置</button>` : ""}
            </div>
          </div>`).join("")}
        ${!d.items.length ? `<div class="empty">没有匹配的疑点</div>` : ""}
      </div>
      ${totalPages > 1 ? `<div class="m-pager">
        <button class="btn btn-sm" id="pgPrev" ${page <= 1 ? "disabled" : ""}>上一页</button>
        <span>${page} / ${totalPages}</span>
        <button class="btn btn-sm" id="pgNext" ${page >= totalPages ? "disabled" : ""}>下一页</button>
      </div>` : ""}
    </div>`;

  $$(".chips .chip").forEach(x => x.onclick = () => renderDoubts(1, x.dataset.s));
  $("#syncBtn").onclick = async () => {
    const r = await api("/api/doubts/sync", {});
    toast(`同步：共 ${r.total}，待复核 ${r.pending}，新增 ${r.new}`);
    renderDoubts(page, status);
  };
  if ($("#pgPrev")) $("#pgPrev").onclick = () => renderDoubts(page - 1, status);
  if ($("#pgNext")) $("#pgNext").onclick = () => renderDoubts(page + 1, status);

  const setStatus = async (el, s) => {
    await api("/api/doubt/status", { qid: el.dataset.q || el.dataset.ok || el.dataset.no || el.dataset.reset, status: s });
    renderDoubts(page, status);
  };
  $$("[data-ok]").forEach(b => b.onclick = () => setStatus(b, "confirmed"));
  $$("[data-no]").forEach(b => b.onclick = () => setStatus(b, "dismissed"));
  $$("[data-reset]").forEach(b => b.onclick = () => setStatus(b, "pending"));
  $$("[data-ai]").forEach(b => b.onclick = async () => {
    if (b.disabled) return;
    b.disabled = true;
    b.textContent = "AI 复核中…";
    try {
      const r = await api(`/api/doubt/recheck/${encodeURIComponent(b.dataset.ai)}`, {});
      if (!r.ok) toast(r.error || "复核失败");
      renderDoubts(page, status);
    } catch (e) {
      b.disabled = false;
      b.textContent = "AI 复核";
      toast("AI 复核失败：" + e.message);
    }
  });
}

/* O1 多设备同步：字节数格式化 + 上次同步摘要（与桌面端同一口径） */
function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}

function syncLastText(s) {
  if (!s || !s.sync_last_at) {
    return "尚未同步过。首次使用：先在本机「上传到云端」，再到另一台设备填同样的地址 / 账号 / 同步口令，点「从云端恢复」。";
  }
  const up = s.sync_last_up_at ? "上传 " + s.sync_last_up_at : "";
  const down = s.sync_last_down_at ? "恢复 " + s.sync_last_down_at : "";
  const dev = s.sync_device ? "· 设备 " + s.sync_device : "";
  const size = s.sync_last_size ? "· " + fmtBytes(s.sync_last_size) : "";
  const when = [up, down].filter(Boolean).join(" / ") || s.sync_last_at;
  return ("上次同步：" + when + " " + dev + " " + size).replace(/\s+/g, " ").trim();
}

/* ---------- 设置 ---------- */

async function renderSettings() {
  const s = await api("/api/settings");
  const bank = await api("/api/update/current").catch(() => null);
  const keyPh = s.deepseek_api_key
    ? `已配置（${s.deepseek_api_key}），不修改请留空` : "sk-...";
  view.innerHTML = `
    <div class="m-index" aria-label="设置分区快速定位">
      <button class="si-btn" type="button" data-sec="sec-m-ai">AI 与学习</button>
      <button class="si-btn" type="button" data-sec="sec-m-look">外观</button>
      <button class="si-btn" type="button" data-sec="sec-m-backup">备份</button>
      <button class="si-btn" type="button" data-sec="sec-m-sync">同步</button>
      <button class="si-btn" type="button" data-sec="sec-m-upd">更新</button>
      <button class="si-btn" type="button" data-sec="sec-m-danger">数据清空</button>
    </div>
    <div class="card" id="sec-m-ai">
      <h3>AI 与学习设置 <span class="save-tag">需保存</span></h3>
      <div class="field">
        <label>DeepSeek 接口地址</label>
        <input id="setBase" class="m-input" value="${esc(s.deepseek_base_url)}"/>
      </div>
      <div class="field">
        <label>API Key</label>
        <input id="setKey" class="m-input" placeholder="${esc(keyPh)}"/>
        <div class="muted">在 platform.deepseek.com 创建；仅保存在本机、仅本账号可见</div>
      </div>
      <div class="field">
        <label>模型</label>
        <input id="setModel" class="m-input" value="${esc(s.deepseek_model)}"/>
        <div class="muted">deepseek-flash（默认，快且支持看图）/ deepseek-v4-pro（更强，费用更高）</div>
      </div>
      <div class="field">
        <label class="check"><input type="checkbox" id="setThink"
          ${s.ai_thinking !== false ? "checked" : ""}/> AI 深度思考</label>
        <div class="muted">默认开启：先推理再作答，图形题更稳但更慢；关闭后回复更快，复杂图更容易看走眼。</div>
      </div>
      <div class="key-guide">
        <b>${UiIcon.html("key", 15)}免费申请 DeepSeek Key（约 2 分钟）</b>
        <ol class="guide-steps">
          <li>浏览器打开 <b>platform.deepseek.com</b>，手机号注册并登录</li>
          <li>左侧菜单进入「API keys」→「创建 API key」</li>
          <li>复制 sk- 开头的密钥，粘贴到上方「API Key」框</li>
          <li>点保存，显示「✓ 已连通」即解锁 AI 命题 / AI 批改</li>
        </ol>
        <div class="guide-copy">
          <button class="btn btn-sm" id="cpBase">复制接口地址</button>
          <button class="btn btn-sm" id="cpModel">复制模型名</button>
        </div>
        <div class="muted">Key 只保存在本机当前账号下，不会上传。不配 Key 也能用：词语填空走预置题库，批改用对照自评。</div>
      </div>
      <div class="field">
        <label>考试日期（首页倒计时）</label>
        <input id="setExam" type="date" class="m-input" value="${esc(s.exam_date || "")}"/>
        <div class="muted">填写后首页顶部显示「距考试还有 N 天」；留空则不显示</div>
      </div>
      <div class="field">
        <label>每日目标（首页进度环）</label>
        <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
          <span>题量 <input id="setGoalQ" type="number" min="0" max="500" step="5"
            class="m-input" style="width:88px;display:inline-block"
            value="${Number(s.daily_goal_questions) || 0}"/> 题/天</span>
          <span>专注 <input id="setGoalM" type="number" min="0" max="1440" step="5"
            class="m-input" style="width:88px;display:inline-block"
            value="${Number(s.daily_goal_minutes) || 0}"/> 分/天</span>
        </div>
        <div class="muted">填 0 表示不设该项；首页环形进度取两项中较低者，都达标才算完成</div>
      </div>
      <div class="field">
        <label>单手翻题</label>
        <label class="check"><input type="checkbox" id="setSwipe"
          ${Pref.get("swipe_paging", true) !== false ? "checked" : ""}/> 左右滑动翻题</label>
        <label class="check" style="margin-top:6px"><input type="checkbox" id="setVolume"
          ${Pref.get("volume_keys", false) === true ? "checked" : ""}/> 音量键翻页（可能影响调节音量）</label>
        <div class="muted">做题页底部已固定「上一题 / 下一题」，单手可达</div>
      </div>
      <div class="field">
        <label class="check"><input type="checkbox" id="setRemindOn"
          ${s.reminder_on ? "checked" : ""}/> 每日学习提醒</label>
        <div style="display:flex;gap:10px;align-items:center;margin-top:8px;flex-wrap:wrap">
          <span>时间 <input id="setRemind" type="time" class="m-input"
            style="width:auto;display:inline-block"
            value="${esc(s.reminder_time || "20:00")}"/></span>
        </div>
        <label class="check" style="margin-top:6px"><input type="checkbox" id="setRemindPlan"
          ${s.reminder_plan_only ? "checked" : ""}/> 仅当今日计划未完成时提醒</label>
        <div class="muted" id="remindState">${esc(reminderStateText())}</div>
        <div class="guide-copy" style="margin-top:8px">
          <button class="btn btn-sm" id="remindPerm">检查通知权限</button>
          <button class="btn btn-sm" id="remindSys">系统通知设置</button>
        </div>
        <div class="muted">APP 内关闭应用也能提醒（系统闹钟）；网页版仅在页面打开时提醒。填了考试日期后，考前 7/3/1 天另有一次提醒。</div>
      </div>
      <button class="btn btn-primary btn-block" id="setSave">保存</button>
      <div class="set-status" id="setStatus"></div>
    </div>
    <div class="card" id="sec-m-look">
      <h3>学习偏好 <span class="save-tag now">立即生效</span></h3>
      <div class="cfg-label">主题</div>
      <div class="type-checks" id="themePick">${Theme.pickerHtml()}</div>
      <div class="muted" style="margin:6px 0 14px">夜间为「宣纸夜景」：暖灰墨底 + 米白文字；「跟随系统」随系统深浅自动切换。</div>
      <div class="cfg-label">字号</div>
      <div class="type-checks" id="fontPick">${FontSize.pickerHtml()}</div>
      <div class="muted" style="margin:6px 0 0">作用于全站文字：题目、长文与界面元素一起缩放，四档差距明显。</div>
      <div class="cfg-label" style="margin-top:14px">字体</div>
      <div class="type-checks" id="fontFacePick">${FontFace.pickerHtml()}</div>
      <div class="muted" style="margin:6px 0 0">系统自带字体，不联网下载；安卓可选「思源宋体 / 思源黑体」，手机缺其他字体会按字体栈自动回退，不会空白或出现方块。</div>
      <label class="check" style="margin-top:12px"><input type="checkbox" id="prefLoose"
        ${FontSize.loose() ? "checked" : ""}/> 行高宽松（长文更透气）</label>
      <label class="check" style="margin-top:12px"><input type="checkbox" id="prefSound"
        ${Pref.get("sound", true) ? "checked" : ""}/> 考场音效（答对、翻页、提醒）</label>
      <label class="check"><input type="checkbox" id="prefPomo"
        ${Pref.get("pomo", true) ? "checked" : ""}/> 做题时显示番茄钟并统计专注时长</label>
    </div>
    <div class="card" id="sec-m-backup">
      <h3>备份与恢复 <span class="save-tag now">即时执行</span></h3>
      <label class="bk-check"><input type="checkbox" id="bkKey"/>
        备份同时包含 API Key（默认不包含）</label>
      <button class="btn btn-primary btn-block" id="bkExport">导出备份并分享</button>
      <button class="btn btn-block" id="bkImport">选择备份文件恢复</button>
      <input type="file" id="bkFile" accept=".zip,application/zip" hidden/>
      <div class="set-status" id="bkStatus"></div>
      <div class="muted" id="bkDiag">检查备份状态…</div>
      <div class="muted">备份含本机全部账号与做题数据，可发微信/存网盘；恢复后账号密码原样可用</div>
    </div>
    <div class="card" id="sec-m-sync">
      <h3>多设备同步（WebDAV） <span class="save-tag">需保存</span></h3>
      <div class="muted" style="margin-bottom:10px">用自己的网盘（坚果云 / Nextcloud）中转备份：<b>包在本机用同步口令加密后才上传，云端只有密文</b>，口令不会发给任何服务器。</div>
      <label class="check"><input type="checkbox" id="syOn"
        ${s.sync_enabled ? "checked" : ""}/> 启用多设备同步</label>
      <div class="field" style="margin-top:10px">
        <label>WebDAV 地址</label>
        <input id="syUrl" class="m-input" placeholder="https://dav.jianguoyun.com/dav/"
          value="${esc(s.sync_url || "")}"/>
        <div class="muted">坚果云：账户信息 → 安全选项 → 添加应用密码；地址填 https://dav.jianguoyun.com/dav/</div>
      </div>
      <div class="field">
        <label>账号</label>
        <input id="syUser" class="m-input" placeholder="登录邮箱" value="${esc(s.sync_user || "")}"/>
      </div>
      <div class="field">
        <label>密码 / 应用密码</label>
        <input id="syPass" class="m-input" type="password" autocomplete="new-password"
          placeholder="${s.sync_has_password ? "已保存，不修改请留空" : "网盘应用密码"}"/>
      </div>
      <div class="field">
        <label>同步口令（加密用，务必牢记）</label>
        <input id="syPhrase" class="m-input" type="password" autocomplete="new-password"
          placeholder="${s.sync_has_passphrase ? "已保存，不修改请留空" : "自定一段口令"}"/>
        <div class="muted">备份包由它派生密钥加密；口令丢了云端数据解不开，换设备填同一口令即可互通</div>
      </div>
      <div class="field">
        <label>远端路径</label>
        <input id="syPath" class="m-input" value="${esc(s.sync_remote_path || "goshore/backup.gsync")}"/>
      </div>
      <label class="check"><input type="checkbox" id="syWifi"
        ${s.sync_wifi_only ? "checked" : ""}/> 仅 Wi-Fi 下同步（移动数据下不自动跑）</label>
      <button class="btn btn-primary btn-block" id="sySave" style="margin-top:12px">保存同步设置</button>
      <button class="btn btn-block" id="syTest">测试连接</button>
      <button class="btn btn-block" id="syUp">上传到云端</button>
      <button class="btn btn-block" id="syDown">从云端恢复</button>
      <div class="set-status" id="syStatus"></div>
      <div class="muted" id="syLast">${esc(syncLastText(s))}</div>
    </div>
    <div class="card" id="sec-m-upd">
      <h3>题库更新 <span class="save-tag now">即时检查</span></h3>
      <div class="kd-row"><span class="kn">当前题库版本</span>
        <span>${bank ? `v${bank.version} · ${bank.docs} 题` : "读取失败"}</span></div>
      <button class="btn btn-block" id="updCheck" style="margin-top:10px">检查更新</button>
      <div class="set-status" id="updCheckStatus"></div>
      <div class="muted">有更新时下载更新包，到「导入 → 题库更新」手动安装；答题记录不受影响</div>
    </div>
    <div class="card danger-zone" id="sec-m-danger">
      <h3>危险区 · 数据清空 <span class="save-tag danger">不可恢复</span></h3>
      <div class="muted" style="margin-bottom:10px">只清个人作答与记录，<b>题库、导入题与辨析卡内容不会被清理</b>。清理前建议先用上面的「导出备份并分享」留一份。</div>
      <button class="btn btn-block danger-btn" data-scope="answers">清空作答记录</button>
      <button class="btn btn-block danger-btn" data-scope="marks">清空错题/标记/笔记/计划</button>
      <button class="btn btn-block danger-btn" data-scope="mastery">清空掌握度</button>
      <button class="btn btn-block danger-btn-solid" data-scope="all">恢复全部默认</button>
      <div class="set-status" id="dangerStatus"></div>
    </div>`;

  // UX-05：设置分区快速定位（按钮 + scrollIntoView，不改 hash，避免触发路由）
  $$(".si-btn").forEach(b => b.onclick = () => {
    const t = document.getElementById(b.dataset.sec);
    if (t) t.scrollIntoView({ behavior: "smooth", block: "start" });
  });

  /* G7 数据清空：两步确认（点两次才执行，不依赖 WebView 的 confirm） */
  const DANGER_DESC = {
    answers: "作答记录、学习时长、速算/公式成绩、时政自测成绩与练习草稿",
    marks: "错题标记与错因、题目笔记、复习计划、学习计划、存疑题",
    mastery: "掌握度与自适应推题的依据（作答记录保留）",
    all: "上述全部个人数据，等同于回到初次使用",
  };
  $$(".danger-btn, .danger-btn-solid").forEach(b => {
    if (!b.dataset.scope) return;
    const label = b.textContent;
    b.onclick = async () => {
      if (!b.dataset.armed) {
        b.dataset.armed = "1";
        b.textContent = `确认清空：${DANGER_DESC[b.dataset.scope] || ""}`;
        safeTimeout(() => {
          if (b.isConnected) { delete b.dataset.armed; b.textContent = label; }
        }, 5000);
        return;
      }
      delete b.dataset.armed;
      b.textContent = label;
      b.disabled = true;
      const box = $("#dangerStatus");
      try {
        const r = await api("/api/data/reset",
          { scope: b.dataset.scope, confirm: true });
        const n = Object.keys(r.deleted || {}).length;
        box.textContent = `已清理 ${r.total || 0} 条记录（${n} 张表）；题库未受影响`;
        box.className = "set-status ok";
      } catch (e) {
        box.textContent = "清理失败：" + e.message;
        box.className = "set-status err";
      } finally {
        b.disabled = false;
      }
    };
  });

  /* O1 多设备同步：保存配置 / 测试连接 / 上传 / 从云端恢复
     确认一律用「两步点击」，不依赖 WebView 的 confirm */
  const syMsg = (t, cls) => {
    const el = $("#syStatus");
    el.textContent = t; el.className = "set-status " + (cls || "");
  };
  // 口令字段只写不回填：留空表示「不修改」，避免每次保存都把已存口令清掉
  const syPatch = () => {
    const p = {
      sync_enabled: $("#syOn").checked,
      sync_wifi_only: $("#syWifi").checked,
      sync_url: $("#syUrl").value.trim(),
      sync_user: $("#syUser").value.trim(),
      sync_remote_path: $("#syPath").value.trim(),
    };
    const pw = $("#syPass").value, ph = $("#syPhrase").value;
    if (pw) p.sync_password = pw;
    if (ph) p.sync_passphrase = ph;
    return p;
  };
  const syLastRefresh = async () => {
    try { $("#syLast").textContent = syncLastText((await api("/api/sync/config")).config); }
    catch (e) {}
  };

  $("#sySave").onclick = async ev => {
    const b = ev.currentTarget;
    b.disabled = true;
    try {
      const r = await api("/api/sync/config", syPatch());
      $("#syPass").value = ""; $("#syPhrase").value = "";
      $("#syLast").textContent = syncLastText(r.config);
      syMsg("同步设置已保存", "ok");
    } catch (e) { syMsg("保存失败：" + e.message, "err"); }
    finally { b.disabled = false; }
  };

  $("#syTest").onclick = async ev => {
    const b = ev.currentTarget;
    b.disabled = true; syMsg("正在连接…");
    try {
      // 未保存也能测：把当前输入框里的地址/账号密码带上
      const p = syPatch();
      const r = await api("/api/sync/test", {
        sync_url: p.sync_url, sync_user: p.sync_user, sync_password: p.sync_password,
      });
      r.ok ? syMsg(r.message + (r.server ? `（${r.server}）` : ""), "ok")
        : syMsg(r.error || "连接测试失败", "err");
    } catch (e) { syMsg("测试失败：" + e.message, "err"); }
    finally { b.disabled = false; }
  };

  $("#syUp").onclick = async ev => {
    const b = ev.currentTarget;
    const orig = "上传到云端";
    if (!b.dataset.armed) {
      b.dataset.armed = "1"; b.textContent = "再点一次确认上传";
      safeTimeout(() => {
        if (b.isConnected) { delete b.dataset.armed; b.textContent = orig; }
      }, 5000);
      return;
    }
    delete b.dataset.armed; b.textContent = orig;
    if ($("#syPhrase").value || $("#syPass").value) {
      syMsg("请先点「保存同步设置」，再上传", "err");
      return;
    }
    b.disabled = true; syMsg("正在打包并加密上传…");
    try {
      const r = await api("/api/sync/up", {});   // 必须带 body，否则 api() 会走 GET
      if (!r.ok) { syMsg(r.error, "err"); return; }
      syMsg(`已上传 ${fmtBytes(r.size)}（加密后）；云端只有密文`, "ok");
      await syLastRefresh();
    } catch (e) { syMsg("上传失败：" + e.message, "err"); }
    finally { b.disabled = false; }
  };

  $("#syDown").onclick = async ev => {
    const b = ev.currentTarget;
    const orig = "从云端恢复";
    const reset = () => {
      delete b.dataset.armed; delete b.dataset.force; b.textContent = orig;
    };
    if (!b.dataset.armed) {
      b.dataset.armed = "1"; delete b.dataset.force;
      b.textContent = "再点一次：用云端覆盖本机";
      safeTimeout(() => { if (b.isConnected) reset(); }, 6000);
      return;
    }
    const force = b.dataset.force === "1";
    b.disabled = true; syMsg("正在下载并解密…");
    try {
      const r = await api("/api/sync/down", { force });
      if (!r.ok && r.conflict) {
        // 冲突：保持 armed 状态，再点一次即带 force 覆盖
        b.dataset.force = "1"; b.dataset.armed = "1";
        b.textContent = "冲突：再点一次用云端覆盖本机";
        syMsg(r.error, "err");
        return;
      }
      if (!r.ok) { syMsg(r.error, "err"); reset(); return; }
      syMsg(`已恢复 ${(r.restored || []).join("、")}，请重新登录账号`, "ok");
      reset();
      await syLastRefresh();
    } catch (e) { syMsg("恢复失败：" + e.message, "err"); reset(); }
    finally { b.disabled = false; }
  };

  Theme.bindPicker($("#themePick"));
  FontSize.bindPicker($("#fontPick"));
  FontFace.bindPicker($("#fontFacePick"));
  $("#prefLoose").onchange = e => FontSize.setLoose(e.target.checked);
  $("#prefSound").onchange = e => Pref.set("sound", e.target.checked);
  $("#prefPomo").onchange = e => {
    Pref.set("pomo", e.target.checked);
    if (!e.target.checked) Pomo.unmount();
  };

  /* N2 学习提醒：权限引导按钮 */
  $("#remindPerm").onclick = () => { $("#remindState").textContent = requestReminderPerm(); };
  $("#remindSys").onclick = () => { $("#remindState").textContent = openReminderSysSettings(); };

  /* 复制接口地址 / 模型名（兼容无 clipboard 权限的 WebView） */
  const copyText = async (text, btn) => {
    try {
      await navigator.clipboard.writeText(text);
    } catch (e) {
      const ta = document.createElement("textarea");
      ta.value = text; document.body.appendChild(ta);
      ta.select(); document.execCommand("copy"); ta.remove();
    }
    const old = btn.textContent;
    btn.textContent = "已复制 ✓";
    setTimeout(() => (btn.textContent = old), 1200);
  };
  $("#cpBase").onclick = e => copyText($("#setBase").value.trim(), e.target);
  $("#cpModel").onclick = e => copyText($("#setModel").value.trim(), e.target);

  $("#setSave").onclick = async () => {
    const patch = {
      deepseek_base_url: $("#setBase").value.trim(),
      deepseek_model: $("#setModel").value.trim(),
      ai_thinking: $("#setThink").checked,
    };
    const k = $("#setKey").value.trim();
    if (k && !k.startsWith("***")) patch.deepseek_api_key = k;
    patch.exam_date = $("#setExam").value.trim();   // N3：空串=清除倒计时
    // N2 学习提醒：偏好落 settings（两端同口径），并立刻排程
    const rOn = $("#setRemindOn").checked;
    const rTime = $("#setRemind").value || "20:00";
    const rPlan = $("#setRemindPlan").checked;
    patch.reminder_on = rOn;
    patch.reminder_time = rTime;
    patch.reminder_plan_only = rPlan;
    setReminderPref({ on: rOn, time: rTime, planOnly: rPlan });
    // G2 每日目标：0 合法（不设目标）
    patch.daily_goal_questions = Math.max(0, parseInt($("#setGoalQ").value, 10) || 0);
    patch.daily_goal_minutes = Math.max(0, parseInt($("#setGoalM").value, 10) || 0);
    // G4 单手翻题：纯前端偏好
    const swEl = $("#setSwipe"), voEl = $("#setVolume");
    if (swEl) Pref.set("swipe_paging", swEl.checked);
    if (voEl) Pref.set("volume_keys", voEl.checked);
    await api("/api/settings", patch);
    // G8：刚改的考试日期要立刻反映到桌面小组件（完成度沿用上一次推送的快照）
    syncWidget(patch.exam_date, Pref.get("widget_done", 0) | 0,
      Pref.get("widget_total", 0) | 0);
    const rs = $("#remindState");
    if (rs) rs.textContent = applyReminder(rOn, rTime, rPlan, patch.exam_date);
    const el = $("#setStatus");
    el.classList.remove("ok", "err");
    // 保存后自动验证连通性（已配过 Key 或本次新填了 Key 才验证）
    const hasKey = !!k || !!s.deepseek_api_key;
    if (!hasKey) {
      el.textContent = "已保存（未配置 Key：词填用预置题、批改用对照自评）";
      return;
    }
    el.textContent = "已保存，正在验证连通性…";
    try {
      const r = await api("/api/settings/test", {});
      if (r.ok) {
        el.textContent = "✓ 已连通，AI 命题 / AI 批改已解锁";
        el.classList.add("ok");
        s.deepseek_api_key = s.deepseek_api_key || "***";  // 本页状态同步
      } else {
        el.textContent = "已保存，但连接失败：" + (r.error || "未知原因");
        el.classList.add("err");
      }
    } catch (e) {
      el.textContent = "已保存，验证请求失败：" + e.message;
      el.classList.add("err");
    }
  };

  /* ---- 备份与恢复 ---- */
  $("#bkExport").onclick = async () => {
    const el = $("#bkStatus");
    el.classList.remove("ok", "err");
    el.textContent = "正在生成备份…";
    try {
      const r = await exportBackup($("#bkKey").checked);
      const size = (r.size / 1024 / 1024).toFixed(1);
      el.classList.add("ok");
      if (r.shared) {
        // App 内：已调起系统分享，保留「存下载目录」作为备选
        el.innerHTML = `✅ 备份已生成（${size} MB），已调起系统分享<br>
          <span class="bk-actions">
            <button class="btn btn-sm" id="bkSaveDl">改为保存到下载目录</button>
          </span>`;
        $("#bkSaveDl").onclick = () => {
          const res = window.GoshorNative.saveToDownloads(r.path);
          el.textContent = res;
          el.classList.toggle("ok", !res.startsWith("ERROR"));
        };
      } else {
        el.textContent = `✅ 备份已生成（${size} MB），已开始下载`;
      }
    } catch (e) {
      el.textContent = "备份失败：" + e.message;
      el.classList.add("err");
    }
  };

  $("#bkImport").onclick = () => $("#bkFile").click();
  $("#bkFile").onchange = async e => {
    const file = e.target.files[0];
    if (!file) return;
    const el = $("#bkStatus");
    el.classList.remove("ok");
    el.textContent = "正在读取并恢复…";
    const bytes = new Uint8Array(await file.arrayBuffer());
    let bin = "";
    for (let i = 0; i < bytes.length; i += 0x8000) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    const r = await api("/api/backup/import",
                        { name: file.name, data_b64: btoa(bin) });
    if (!r.ok) {
      el.textContent = "恢复失败：" + r.error;
      return;
    }
    clearStaticCaches();
    if (r.accounts) {
      // 整包恢复：账号库已替换，回到登录页用原账号密码登录
      el.textContent = `✅ 已恢复 ${r.accounts.length} 个账号（${r.answers} 次作答），请重新登录`;
      el.classList.add("ok");
      setTimeout(() => { location.hash = "#/login"; }, 1200);
      return;
    }
    el.textContent = `✅ 已恢复：${r.answers} 次作答等数据`;
    el.classList.add("ok");
    route();  // 用恢复后的数据重渲染
  };

  const bkDiag = $("#bkDiag");
  api("/api/backup/status").then(r => {
    if (!r || !r.ok) { bkDiag.textContent = "备份自检失败，请先导出并检查数据文件"; return; }
    const mb = (r.user_bytes / 1024 / 1024).toFixed(1);
    const when = r.last_backup_at ? r.last_backup_at.replace("T", " ").slice(0, 16) : "还没有导出过";
    bkDiag.textContent = `个人库 ${mb} MB · ${r.answers} 条作答 · ${r.notes} 条笔记 · 上次导出：${when}`;
  }).catch(() => { bkDiag.textContent = "备份自检失败，请稍后重试"; });

  /* ---- 题库更新：检查 GitHub Releases ---- */
  $("#updCheck").onclick = async () => {
    const el = $("#updCheckStatus");
    el.classList.remove("ok", "err");
    el.textContent = "正在检查…";
    try {
      const r = await api("/api/update/check");
      if (!r.ok) {
        el.textContent = r.error || "检查失败，可手动选择更新包";
        el.classList.add("err");
      } else if (r.has_update) {
        el.textContent = `发现新版本 v${r.latest}（当前 v${r.current.version}），` +
          "请下载更新包后到「导入 → 题库更新」安装";
        el.classList.add("ok");
      } else {
        el.textContent = `已是最新（v${r.current.version}）`;
        el.classList.add("ok");
      }
    } catch (e) {
      el.textContent = "检查失败，可手动选择更新包";
      el.classList.add("err");
    }
  };
}


/* ---------- 做题记录 ---------- */

async function renderHistory() {
  const LIMIT = 50;
  let offset = 0, loading = false;
  view.innerHTML = `
    <div class="muted" id="hiCount"></div>
    <div id="hiList"></div>
    <div id="hiMore"></div>`;

  const fmtTime = ts => {
    const d = new Date(ts * 1000);
    const p = n => String(n).padStart(2, "0");
    return `${d.getMonth() + 1}月${d.getDate()}日 ${p(d.getHours())}:${p(d.getMinutes())}`;
  };
  const fmtMs = ms => {
    if (ms == null) return "";
    return ms >= 60000 ? `${(ms / 60000).toFixed(1)}分`
                       : `${Math.round(ms / 1000)}秒`;
  };

  const load = async () => {
    if (loading) return;
    loading = true;
    $("#hiMore").innerHTML = `<div class="muted">加载中…</div>`;
    const d = await api(`/api/history?limit=${LIMIT}&offset=${offset}`);
    $("#hiCount").textContent = `共 ${d.total} 次作答`;
    if (!d.items.length) {
      $("#hiList").innerHTML = `<div class="empty">还没有做题记录<br>去刷一套题吧</div>`;
      $("#hiMore").innerHTML = "";
      loading = false;
      return;
    }
    $("#hiList").insertAdjacentHTML("beforeend", d.items.map(it => `
      <div class="hi-item">
        <span class="hi-badge ${it.correct ? "ok" : "no"}">${it.correct ? "✓" : "✗"}</span>
        <div class="hi-main">
          <div class="hi-title">${esc(it.title)}</div>
          <div class="hi-sub">${fmtTime(it.created_at)} · ${esc(it.module || "")}
            · 选 ${esc(it.selected || "-")} · ${fmtMs(it.ms)}</div>
        </div>
      </div>`).join(""));
    offset += d.items.length;
    $("#hiMore").innerHTML = offset < d.total
      ? `<button class="btn btn-block" id="hiLoadMore">加载更多（剩 ${d.total - offset}）</button>`
      : (d.total > LIMIT ? `<div class="muted" style="text-align:center">— 已全部加载 —</div>` : "");
    if ($("#hiLoadMore")) $("#hiLoadMore").onclick = load;
    loading = false;
  };
  await load();
}


/* ---------- 轻量 Markdown（解析用） ----------
   规则与桌面端 static/app.js 的 md() 逐条对齐（tools/check_md_parity.mjs 守着）：
   · 无序 `- ` / `* `；有序 `1. ` / `1、 `（都要求后面有空格，行首不留缩进）
   · 标题 `##`~`######`（单个 `#` 不算标题，与桌面端一致）
   · 行内 `code`、`**加粗**`、图片 `![alt](url)`、`[[双链]]` 取显示名
   · 连续普通行合并进同一个 <p> 并用 <br> 换行（桌面端同款，避免移动端双倍行距）
   · `>` 不构成引用块——桌面端 esc 先于分行，`>` 早已变成 `&gt;`，两端都是普通文本
   只差标签名与 class：桌面 <strong>/<h4>/<ul>、移动 <b>/<div class="md-h">/<ul class="md-list">。
   校验器按「块序列 + 块内文本」归一后比对，标签差异不算不一致。
   刻意保留的差异：空输入返回占位文案（桌面返回空串）；裸 HTML 一律转义
   （桌面有白名单放行 <br>/<sub> 等题库原文标签，移动更保守，防注入）。 */
function stripWl(s) {
  return String(s).replace(/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g, (_, p, l) => l || p.split("/").pop());
}

function md(text) {
  const lines = stripWl(String(text ?? "")).replace(/\r/g, "").split("\n");
  const inline = t => restoreEntities(esc(t))
    .replace(/!\[([^\]]*)\]\(([^)]+)\)/g, (_, a, u) => `<img alt="${a}" src="${u}">`)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
  let html = "", listTag = "";
  const para = [];
  const flushPara = () => { if (para.length) { html += `<p class="md-p">${para.join("<br>")}</p>`; para.length = 0; } };
  const closeList = () => { if (listTag) { html += `</${listTag}>`; listTag = ""; } };
  for (const ln of lines) {
    const ul = ln.match(/^[-*]\s+(.*)$/);
    const ol = ln.match(/^\d+[.、]\s+(.*)$/);
    const hd = ln.match(/^(#{2,6})\s+(.*)$/);
    if (ul || ol) {
      flushPara();
      const tag = ul ? "ul" : "ol";
      if (listTag !== tag) { closeList(); html += `<${tag} class="md-list">`; listTag = tag; }
      html += "<li>" + inline((ul || ol)[1]) + "</li>";
    } else if (hd) {
      flushPara(); closeList();
      html += `<div class="md-h">${inline(hd[2])}</div>`;
    } else if (ln.trim() === "") {
      flushPara(); closeList();
    } else {
      closeList();
      para.push(inline(ln));
    }
  }
  flushPara(); closeList();
  return html || '<p class="muted">（无内容）</p>';
}

/* ---------- 速算 ---------- */

const SPEED_TYPES = {
  arith: "基础四则", div_trunc: "截位直除", frac_pct: "百化分",
  base_growth: "基期计算", growth_amt: "增长量计算",
};

async function renderSpeed() {
  const cfg = { types: ["arith"], challenge: false, digits: 3, n: 10 };
  const run = {
    items: [], idx: 0, correct: 0, times: [], records: [],
    answered: false, deadline: 0, timerH: 0, finished: false,
  };

  view.innerHTML = `
    <div class="page-head">
      <h2>速算训练</h2>
      <p class="muted">题目程序生成、无限题量；每轮 1～3 分钟，把计算练成肌肉记忆</p>
    </div>
    <div id="speedBody"></div>`;
  const body = $("#speedBody");

  function showConfig() {
    body.innerHTML = `
      <div class="card">
        <div class="cfg-label">选择题型</div>
        <div class="type-checks types">
          ${Object.entries(SPEED_TYPES).map(([k, v]) =>
            `<div class="type-check ${cfg.types.includes(k) ? "on" : ""}" data-t="${k}">${v}</div>`).join("")}
        </div>
        <label class="check"><input type="checkbox" id="challenge"> 60 秒限时挑战</label>
        <div id="normalCfg">
          <div class="cfg-label">难度</div>
          <div class="type-checks lv">
            ${[["easy", "入门", 2], ["mid", "中等", 3], ["hard", "困难", 4]].map(([k, v, d]) =>
              `<div class="type-check ${cfg.digits === d ? "on" : ""}" data-lv="${k}" data-d="${d}">${v}</div>`).join("")}
          </div>
          <div class="cfg-line">
            <span>数字位数
              <select id="digits">${[2, 3, 4].map(n =>
                `<option ${cfg.digits === n ? "selected" : ""}>${n}</option>`).join("")}</select></span>
            <span>题量 <input type="number" id="n" value="10" min="5" max="50" style="width:72px"></span>
          </div>
        </div>
        <button class="btn btn-primary btn-block" id="start">开始训练</button>
      </div>
      <div class="card"><h3>最近记录</h3><div id="history"></div></div>
      <div class="card" id="typeStatsPanel" hidden><h3>分题型统计</h3><div id="typeStats"></div></div>`;

    (async () => {
      try {
        const ts = await api("/api/speed/type-stats");
        if (ts.items.length) {
          $("#typeStatsPanel").hidden = false;
          $("#typeStats").innerHTML = ts.items.map(x => `
            <div class="mod-bar-row">
              <span class="name">${SPEED_TYPES[x.type] || x.type}</span>
              <span class="track"><span class="fill" style="width:${x.rate}%"></span></span>
              <span class="pct">${x.ok}/${x.n} · ${x.avg_s}s</span>
            </div>`).join("");
        }
      } catch (e) {}
    })();

    $$(".type-checks.types .type-check", body).forEach(t => t.onclick = () => {
      const k = t.dataset.t;
      cfg.types = cfg.types.includes(k)
        ? cfg.types.filter(x => x !== k) : [...cfg.types, k];
      t.classList.toggle("on");
    });
    // 难度 → 数字位数（入门 2 位 / 中等 3 位 / 困难 4 位）
    const syncLv = () => $$(".type-checks.lv .type-check", body).forEach(x =>
      x.classList.toggle("on", +x.dataset.d === cfg.digits));
    $$(".type-checks.lv .type-check", body).forEach(t => t.onclick = () => {
      cfg.digits = +t.dataset.d;
      syncLv();
      const sel = $("#digits");
      if (sel) sel.value = String(cfg.digits);
    });
    $("#challenge").onchange = e => {
      cfg.challenge = e.target.checked;
      $("#normalCfg").style.opacity = cfg.challenge ? .45 : 1;
      $("#normalCfg").style.pointerEvents = cfg.challenge ? "none" : "auto";
    };
    $("#digits").onchange = e => { cfg.digits = +e.target.value; syncLv(); };
    $("#n").oninput = e => (cfg.n = Math.max(5, Math.min(50, +e.target.value || 10)));
    $("#start").onclick = start;
    loadHistory();
  }

  async function loadHistory() {
    const h = await api("/api/speed/history");
    const box = $("#history");
    if (!box) return;
    box.innerHTML = h.items.length
      ? h.items.slice(0, 8).map(r => `
        <div class="hist-row">
          <span>${r.correct}/${r.total} 正确${r.config.challenge ? " · 60s" : ""}</span>
          <span class="muted">${new Date(r.created_at * 1000).toLocaleDateString("zh-CN")}</span>
        </div>`).join("")
      : `<div class="empty">还没有记录</div>`;
  }

  async function start() {
    if (!cfg.types.length) return toast("请至少选择一种题型");
    inRun = true; runFrom = "#/speed";
    Pomo.mount();
    run.items = []; run.idx = 0; run.correct = 0;
    run.times = []; run.records = []; run.finished = false;
    run.roundStart = Date.now();
    if (cfg.challenge) {
      run.deadline = Date.now() + 60000;
      run.timerH = safeInterval(() => {
        const t = $("#timer");
        if (t) {
          const left = Math.max(0, run.deadline - Date.now());
          t.textContent = (left / 1000).toFixed(1);
          if (left <= 0 && !run.answered) finish();
        }
      }, 100);
    }
    await refill();
    showProblem();
  }

  async function refill() {
    const n = cfg.challenge ? 10 : cfg.n;
    const res = await api("/api/speed/generate", {
      config: { types: cfg.types, digits: cfg.digits }, n,
    });
    run.items.push(...res.items);
  }

  function showProblem() {
    if (run.idx >= run.items.length) return finish();
    const p = run.items[run.idx];
    run.answered = false;
    const qStart = Date.now();
    body.innerHTML = `
      <div class="card">
        <div class="speed-top">
          <span class="speed-prog">${cfg.challenge
            ? `已答对 ${run.correct} 题`
            : `第 ${run.idx + 1}/${run.items.length} 题 · 已对 ${run.correct}`}</span>
          ${cfg.challenge ? '<span class="timer-big" id="timer">60.0</span>' : ""}
        </div>
        <div class="speed-q">${esc(p.q)}</div>
        ${p.input === "choice" ? `
          <div class="speed-opts">
            ${p.options.map(o =>
              `<button class="speed-opt" data-l="${o.label}">${o.label}. ${esc(o.text)}</button>`).join("")}
          </div>` : `
          <div class="speed-num-row">
            <input type="text" id="numAnswer" inputmode="decimal"
              placeholder="${p.input === "fraction" ? "如 1/8" : "答案"}">
            <button class="btn btn-primary" id="numOk">确定</button>
          </div>`}
        <div class="speed-explain" id="explain"></div>
      </div>`;
    animIn(body);

    const judge = (isCorrect) => {
      if (run.answered) return;
      run.answered = true;
      run.times.push(Date.now() - qStart);
      if (isCorrect) run.correct++;
      run.records.push({ item: p, right: isCorrect });
      noteResult(isCorrect);
      $("#explain").innerHTML =
        (isCorrect ? '<span class="right-yes">✔ 正确　</span>'
                   : '<span class="right-no">✘ 错误　</span>')
        + esc(p.explain);
      const advance = () => { run.idx++; next(); };
      if (isCorrect || cfg.challenge) safeTimeout(advance, cfg.challenge ? 450 : 600);
      else {
        const btn = document.createElement("button");
        btn.className = "btn btn-primary btn-sm";
        btn.textContent = "下一题";
        btn.style.marginLeft = "10px";
        btn.onclick = advance;
        $("#explain").appendChild(btn);
      }
    };

    const fracEq = (a, b) => {
      const parse = s => {
        const m = String(s).replace(/／/g, "/").replace(/\s/g, "")
          .match(/^(-?\d+)\/(\d+)$/);
        return m ? [+m[1], +m[2]] : null;
      };
      const x = parse(a), y = parse(b);
      return !!(x && y && y[1] !== 0 && x[0] * y[1] === x[1] * y[0]);
    };
    const check = val => {
      if (p.input === "fraction") return fracEq(val, p.answer);
      if (p.tolerance)
        return Math.abs(parseFloat(val) - parseFloat(p.answer)) <= p.tolerance;
      return parseFloat(val) === parseFloat(p.answer);
    };

    if (p.input === "choice") {
      $$(".speed-opt", body).forEach(b => b.onclick = () => {
        $$(".speed-opt", body).forEach(x => (x.disabled = true));
        const right = b.dataset.l === p.answer;
        b.classList.add(right ? "correct" : "wrong");
        if (!right) {
          const c = $(`.speed-opt[data-l="${p.answer}"]`, body);
          c && c.classList.add("correct");
        }
        judge(right);
      });
    } else {
      const inp = $("#numAnswer");
      inp.focus();
      const submit = () => {
        const v = inp.value.trim();
        if (!v) return;
        $("#numOk").disabled = true;
        inp.disabled = true;
        judge(check(v));
      };
      $("#numOk").onclick = submit;
      inp.addEventListener("keydown", e => e.key === "Enter" && submit());
    }
  }

  function next() {
    if (cfg.challenge && Date.now() >= run.deadline) return finish();
    if (run.idx >= run.items.length) {
      if (cfg.challenge) refill().then(showProblem);
      else finish();
    } else showProblem();
  }

  let recordInfo = null;
  async function finish() {
    if (run.finished) return;
    run.finished = true;
    Pomo.unmount();
    clearInterval(run.timerH);
    const done = run.records.length;
    const total = cfg.challenge ? done : run.items.length;
    const avgMs = run.times.length
      ? Math.round(run.times.reduce((a, b) => a + b, 0) / run.times.length) : 0;
    if (total > 0) {
      const details = run.records.map((r, i) =>
        ({ type: r.item.type, correct: r.right, ms: run.times[i] || 0 }));
      const payload = {
        config: { types: cfg.types, digits: cfg.digits, challenge: cfg.challenge },
        total, correct: run.correct, avg_ms: avgMs, details,
      };
      // 普通模式按“完成一轮的总用时”记个人纪录（越短越快）
      if (!cfg.challenge && done) {
        payload.best_key = `normal:${cfg.types.join("+")}:${cfg.digits}d:${total}q`;
        payload.round_ms = Date.now() - run.roundStart;
      }
      const rr = await api("/api/speed/result", payload);
      recordInfo = rr && rr.record ? rr.record : null;
      if (recordInfo && recordInfo.new_record) {
        Snd.pop(); confetti(40);
      }
    }
    const wrongs = run.records.filter(r => !r.right);
    body.innerHTML = `
      <div class="card result-card">
        <h3>${cfg.challenge ? "60 秒挑战结束" : "本轮完成"}</h3>
        ${recordInfo ? `<div class="record-banner ${recordInfo.new_record ? "new" : ""}">
          ${recordInfo.new_record
            ? `${UiIcon.html("trophy", 14)}刷新个人纪录！`
            : (recordInfo.first ? "已建立个人纪录基准" : "个人纪录")}
          ${Math.floor(recordInfo.best_ms / 60000)}分
          ${Math.round((recordInfo.best_ms % 60000) / 1000)}秒
        </div>` : ""}
        <div class="result-grid">
          <div><b>${run.correct}</b><span>正确数</span></div>
          <div><b>${total}</b><span>总题数</span></div>
          <div><b>${avgMs ? (avgMs / 1000).toFixed(1) + "s" : "-"}</b><span>平均用时</span></div>
        </div>
        <button class="btn btn-primary btn-block" id="again">再来一轮</button>
        <button class="btn btn-block" id="cfgBtn">返回配置</button>
      </div>
      ${wrongs.length ? `<div class="card"><h3>本轮错题（${wrongs.length}）</h3>
        ${wrongs.map(w => `<div class="wrong-q">${esc(w.item.q)}</div>`).join("")}</div>` : ""}`;
    $("#again").onclick = start;
    $("#cfgBtn").onclick = showConfig;
  }

  showConfig();
}

/* ---------- 词语填空 ---------- */

async function renderWordfill() {
  const [stats, set] = await Promise.all([
    api("/api/wordfill/stats"), api("/api/settings")]);
  const hasKey = !!set.deepseek_api_key;  // 有 Key=AI 命题；无 Key=预置题降级
  const cfg = { category: "", difficulty: "mid", n: 5 };
  const run = { items: [], idx: 0, correct: 0, startedAt: 0, answered: false };

  view.innerHTML = `
    <div class="page-head">
      <h2>词语填空</h2>
      <p class="muted">${hasKey
        ? "DeepSeek 按真题风格命题"
        : "免 Key 模式 · 预置真题风格题库"} · 题库已有 ${stats.total_questions} 道 · 累计作答 ${stats.total_answers} 次</p>
      ${hasKey ? "" : `<div class="key-tip" id="wfKeyTip">配置 DeepSeek Key 可解锁 AI 命题 →</div>`}
    </div>
    <div id="wfBody"></div>`;
  const body = $("#wfBody");
  const keyTip = $("#wfKeyTip");
  if (keyTip) keyTip.onclick = () => (location.hash = "#/settings");

  function showConfig() {
    body.innerHTML = `
      <div class="card">
        <div class="cfg-label">考查类型</div>
        <div class="type-checks">
          ${["", "成语", "实词", "混搭"].map(c =>
            `<div class="type-check ${cfg.category === c ? "on" : ""}" data-c="${c}">${c || "全部"}</div>`).join("")}
        </div>
        <div class="cfg-label">难度</div>
        <div class="type-checks">
          ${[["easy", "入门"], ["mid", "中等"], ["hard", "困难"]].map(([k, v]) =>
            `<div class="type-check ${cfg.difficulty === k ? "on" : ""}" data-d="${k}">${v}</div>`).join("")}
        </div>
        <div class="cfg-line">
          <span>题量 <input type="number" id="wfN" value="${cfg.n}" min="3" max="10" style="width:72px"></span>
        </div>
        <p class="muted">${hasKey
          ? "AI 生成约 10～30 秒/题，生成后自动入库"
          : "预置题库即时开始，无需等待；配 Key 后可用 AI 命题扩充题量"}</p>
        <button class="btn btn-primary btn-block" id="wfStart">开始练习</button>
      </div>`;

    $$("[data-c]", body).forEach(el => el.onclick = () => {
      cfg.category = el.dataset.c;
      $$("[data-c]", body).forEach(x => x.classList.toggle("on", x === el));
    });
    $$("[data-d]", body).forEach(el => el.onclick = () => {
      cfg.difficulty = el.dataset.d;
      $$("[data-d]", body).forEach(x => x.classList.toggle("on", x === el));
    });
    $("#wfN").oninput = e =>
      (cfg.n = Math.min(10, Math.max(3, +e.target.value || 5)));
    $("#wfStart").onclick = start;
  }

  async function start() {
    body.innerHTML = `
      <div class="card" style="text-align:center;padding:40px 0">
        <div>${hasKey ? "DeepSeek 正在命题中，请稍候…" : "正在抽题…"}</div>
        <p class="muted">${hasKey ? "通常需要 10～60 秒" : "预置题库随机出题"}</p>
      </div>`;
    try {
      const res = await api("/api/wordfill/practice", cfg);
      if (!res.items.length) {
        body.innerHTML = `
          <div class="card">
            <div class="empty">生成失败，请先到「设置」填写 API Key</div>
            <button class="btn btn-block" id="wfBack">返回</button>
          </div>`;
        $("#wfBack").onclick = showConfig;
        return;
      }
      run.items = res.items;
      run.idx = 0;
      run.correct = 0;
      inRun = true; runFrom = "#/wordfill";
      Pomo.mount();
      showQ();
    } catch (e) {
      body.innerHTML = `
        <div class="card">
          <div class="empty">请求失败：${esc(e.message)}</div>
          <button class="btn btn-block" id="wfBack">返回</button>
        </div>`;
      $("#wfBack").onclick = showConfig;
    }
  }

  function showQ() {
    const q = run.items[run.idx];
    run.answered = false;
    run.startedAt = Date.now();
    const diffName = q.difficulty === "easy" ? "入门"
      : q.difficulty === "hard" ? "困难" : "中等";
    body.innerHTML = `
      <div class="card">
        <div class="speed-top">
          <span class="speed-prog">第 ${run.idx + 1}/${run.items.length} 题 · 已对 ${run.correct}</span>
          <span class="tag-mini">${esc(q.category)} · ${esc(diffName)}</span>
        </div>
        <div class="wf-passage">${esc(q.passage)}</div>
        <div class="wf-opts">
          ${q.options.map(o =>
            `<div class="opt" data-label="${o.label}"><span class="ol">${o.label}</span><span>${esc(o.text)}</span></div>`).join("")}
        </div>
        <div id="wfAnalysis"></div>
      </div>`;
    animIn(body);

    $$(".opt", body).forEach(op => op.onclick = () => {
      if (run.answered) return;
      run.answered = true;
      const sel = op.dataset.label;
      const correct = sel === q.answer;
      if (correct) run.correct++;
      $$(".opt", body).forEach(o => {
        o.classList.add("disabled");
        if (o.dataset.label === q.answer) o.classList.add("correct");
        if (o.dataset.label === sel && !correct) o.classList.add("wrong");
      });
      const ms = Date.now() - run.startedAt;
      api("/api/wordfill/answer", { qid: q.id, selected: sel, correct, ms });
      noteResult(correct);
      $("#wfAnalysis").innerHTML = `
        <div class="note-section">
          <div class="sec-title">${correct ? "✔ 回答正确" : "✘ 回答错误"} · 解析</div>
          <div class="md-body">${md(q.analysis)}</div>
          ${q.words && q.words.length
            ? `<p class="muted">核心词：${q.words.map(esc).join(" · ")}</p>` : ""}
          <button class="btn btn-primary btn-block" id="wfNext">
            ${run.idx === run.items.length - 1 ? "完成" : "下一题"}</button>
        </div>`;
      $("#wfNext").onclick = () => {
        run.idx++;
        if (run.idx >= run.items.length) finish();
        else showQ();
      };
    });
  }

  function finish() {
    Pomo.unmount();
    const total = run.items.length;
    body.innerHTML = `
      <div class="card result-card" style="text-align:center">
        <h3>本轮完成</h3>
        <div class="result-grid">
          <div><b>${run.correct}</b><span>答对</span></div>
          <div><b>${total}</b><span>总题数</span></div>
          <div><b>${Math.round(run.correct / total * 100)}%</b><span>正确率</span></div>
        </div>
        <button class="btn btn-primary btn-block" id="again">再来一轮</button>
        <button class="btn btn-block" id="cfgBtn">返回配置</button>
      </div>`;
    $("#again").onclick = start;
    $("#cfgBtn").onclick = showConfig;
  }

  showConfig();
}

/* ---------- 我的 ---------- */

/* ---------- G3 我的笔记（集中浏览） ---------- */
async function renderNotes() {
  const res = await api("/api/notes");
  const items = (res && res.items) || [];
  view.innerHTML = `
    <div class="card">
      <h3>我的笔记</h3>
      <div class="meta">共 ${items.length} 条 · 点标题回到原题</div>
      ${items.length ? `<button class="btn btn-block" id="noteClearAll" style="margin-top:8px">清空全部笔记</button>` : ""}
    </div>
    <div id="noteList">${NoteBox.listHtml(items)}</div>`;
  NoteBox.bindList(() => {
    const rows = document.querySelectorAll("#noteList .note-row");
    if (!rows.length) {
      const ca = $("#noteClearAll"); if (ca) ca.remove();
      $("#noteList").innerHTML = NoteBox.listHtml([]);
    }
  });
  const ca = $("#noteClearAll");
  if (ca) ca.onclick = async () => {
    if (!confirm("确定清空全部笔记吗？此操作不可撤销。")) return;
    ca.disabled = true;
    try { await api("/api/note/clear", {}); } catch (e) {}
    route();
  };
}

async function renderMe() {
  const rep = await api("/api/report/weekly");
  const s = rep.summary || {};
  const native = window.GoshorNative;
  const mode = native && native.isHosted && native.isHosted() === "1"
    ? (native.mode ? native.mode() : "lan")
    : "browser";
  const accountCard = ME && !ME.isGuest ? `
    <div class="card account-card">
      <div class="acct">
        <div class="acct-avatar">${esc(ME.username.slice(0, 1))}</div>
        <div class="acct-info">
          <b>${esc(ME.username)}</b>
          <small>本地账号 · 数据独立保存</small>
        </div>
      </div>
      <div style="display:flex;gap:10px;margin-top:12px">
        <button class="btn btn-block" id="switchBtn">切换账号</button>
        <button class="btn btn-block" id="logoutBtn">退出登录</button>
      </div>
    </div>` : `
    <div class="card account-card">
      <div class="acct">
        <div class="acct-avatar guest">客</div>
        <div class="acct-info">
          <b>游客模式</b>
          <small>注册账号，拥有独立学习数据</small>
        </div>
      </div>
      <div style="display:flex;gap:10px;margin-top:12px">
        <a class="btn btn-block" href="#/login">登录</a>
        <a class="btn btn-primary btn-block" href="#/register">注册</a>
      </div>
    </div>`;
  view.innerHTML = `
    ${accountCard}
    <section class="card study-me-links"><h3>学习与数据</h3><div class="study-quick-grid"><a href="#/reports"><b>学习报告</b><small>周报、时长与做题记录</small></a><a href="#/summary"><b>学习总览</b><small>称号、连对与今日报告导出</small></a><a href="#/manage"><b>题库管理</b><small>检索、导入、疑点与私有题目</small></a><a href="#/settings"><b>设置与数据</b><small>外观、提醒、同步与备份</small></a><a href="#/all"><b>全部功能</b><small>完整功能目录</small></a><a href="#/plan"><b>学习计划</b><small>每日安排与能力雷达</small></a><a href="#/help"><b>使用指南</b><small>三步上手与重看新手引导</small></a></div></section>
    ${mode === "lan" ? `
    <div class="card">
      <h3>App 服务器设置</h3>
      <div class="kd-row"><span class="kn">当前服务器</span><span>${esc((window.GoshorNative && window.GoshorNative.getHost && window.GoshorNative.getHost()) || "")}</span></div>
      <div style="margin-top:10px"><button class="btn btn-block" id="hostBtn">修改服务器地址</button></div>
    </div>` : ""}
    <div class="card">
      <h3>本周诊断（${esc(rep.range || "")}）</h3>
      <div class="stat-grid" style="margin-top:4px">
        <div class="stat"><b>${s.total ?? 0}</b><span>本周做题</span></div>
        <div class="stat"><b>${s.minutes ?? 0}</b><span>分钟 · ${s.days ?? 0} 天</span></div>
      </div>
      ${(rep.compare || []).length ? `
        <div style="margin-top:10px">${rep.compare.map(m => `
          <div class="kd-row" style="padding:5px 0;border-top:1px solid var(--line-soft)">
            <span class="kn">${esc(m.module)}</span>
            <span>${m.n} 题 · ${m.rate}%${m.d_rate != null ?
              ` <span style="color:${m.d_rate >= 0 ? "var(--green)" : "var(--cinnabar)"}">
                ${m.d_rate >= 0 ? "↑" : "↓"}${Math.abs(m.d_rate)}</span>` : ""}</span>
          </div>`).join("")}</div>` : ""}
    </div>
    <div class="card">
      <h3>本周建议</h3>
      ${(rep.advice || []).map(a => `<div style="padding:7px 0;border-top:1px solid var(--line-soft);font-size:calc(14px * var(--fs))">${esc(a)}</div>`).join("")}
      <a class="btn btn-sm btn-block" href="#/time" style="margin-top:10px">查看用时分析 →</a>
      <a class="btn btn-sm btn-block" href="#/notes" style="margin-top:8px">我的笔记 →</a>
    </div>
    ${mode === "browser" ? `
    <div class="card">
      <h3>添加到主屏幕</h3>
      <p class="muted" style="margin:0;font-size:calc(13.5px * var(--fs))">
        手机浏览器打开本页后：<br>
        · 苹果 Safari：底部分享 →「添加到主屏幕」<br>
        · 安卓 Chrome：右上角菜单 →「添加到主屏幕」<br>
        之后从桌面图标打开即是全屏 App 形态。
      </p>
    </div>
    <a class="entry" href="/api/app-apk"><span class="ei">${UiIcon.svg("download", 20)}</span>
      <span class="et"><b>下载安卓安装包</b><small>APK · 允许安装未知来源后打开</small></span><span class="go">›</span></a>
    <a class="entry" href="/" target="_blank"><span class="ei">${UiIcon.svg("desktop", 20)}</span>
      <span class="et"><b>电脑完整版</b><small>新标签页打开桌面端</small></span><span class="go">›</span></a>` : ""}`;

    const hb = $("#hostBtn");
    if (hb) hb.onclick = () => {
      // 桥未注入（浏览器打开 / 宿主未实现）时没有可改的地址，直接提示而不是抛 ReferenceError
      const N = window.GoshorNative;
      if (!N || !N.getHost || !N.setHost) {
        alert("当前环境不支持修改服务器地址（仅 App 内可用）");
        return;
      }
      const v = prompt("输入电脑局域网地址（host:port）：", N.getHost());
      if (v && v.trim()) N.setHost(v.trim());
    };

    const logoutBtn = $("#logoutBtn"), switchBtn = $("#switchBtn");
    if (logoutBtn) logoutBtn.onclick = async () => {
      if (!confirm("确定退出当前账号吗？")) return;
      logoutBtn.disabled = true;
      try {
        ME = await api("/api/auth/logout", {});
        location.hash = "#/login";
      } catch (e) {
        toast(e.message);
        logoutBtn.disabled = false;
      }
    };
    if (switchBtn) switchBtn.onclick = () => { location.hash = "#/login"; };
}

/* ---------- 综应C·论证评价训练器 ---------- */
const ARG_TAX = ["以偏概全", "偷换概念", "强加因果", "因果倒置", "类比不当", "数据误用",
  "绝对化表述", "诉诸权威", "非黑即白", "论据不充分"];

async function renderArgument() {
  const seg = location.hash.replace(/^#\//, "").split("/");
  if (seg[1]) return renderArgumentDo(seg[1]);
  const ov = await api("/api/argument/overview");
  const qs = ov.quiz_stats;
  view.innerHTML = `
    <div class="card arg-quiz-entry">
      <b>${UiIcon.html("scale", 14)}错误辨析快练</b>
      <div class="meta">${qs.total ? `累计 ${qs.total} 题 · 答对 ${qs.right}` : "给一句论证判断错在哪类，每组 5 题"}</div>
      <button class="btn btn-primary btn-block" id="argGoQuiz">开练</button>
    </div>
    <div class="card"><b>论证错误 12 类</b>
      <div class="arg-tax-wrap">${ov.taxonomy.map(t => `<span class="arg-tax">${t}</span>`).join("")}</div>
      <div class="meta">判定三步：找结论 → 看论据 → 问「论据真能推出结论吗」</div>
    </div>
    ${ov.items.map(m => `
      <div class="card">
        <b>${esc(m.title)}</b>
        <div class="meta">${esc(m.source)} · 找 ${m.max_marks} 处 · ${m.max_marks * 10}分
          ${m.attempts ? ` · 最佳 ${m.best}` : " · 未练过"}</div>
        <button class="btn btn-primary btn-block arg-open" data-id="${m.id}">开始训练</button>
      </div>`).join("")}`;
  $("#argGoQuiz").onclick = () => (location.hash = "#/argument-quiz");
  $$(".arg-open").forEach(b => b.onclick = () => (location.hash = "#/argument/" + b.dataset.id));
}

async function renderArgumentDo(mid) {
  const m = await api("/api/argument/material/" + mid);
  const MAX = m.max_marks;
  let tax = ARG_TAX;
  try { tax = (await api("/api/argument/overview")).taxonomy; } catch {}
  const state = { marks: {} };

  view.innerHTML = `
    <div class="card arg-prompt">${esc(m.prompt)}</div>
    <div class="card arg-material" id="argSents">
      ${m.sentences.map(s => `
        <div class="arg-sent" data-i="${s.i}">
          <span class="arg-sn">${s.i + 1}</span>
          <span class="arg-stext">${esc(s.text)}</span>
          <span class="arg-badge" style="display:none"></span>
        </div>`).join("")}
    </div>
    <div class="arg-submit-bar">
      <span id="argCount">已标 0/${MAX} 处</span>
      <button class="btn btn-primary" id="argSubmit" disabled>交卷判分</button>
    </div>
    <div id="argResult"></div>`;

  const sentsEl = $("#argSents");
  const refreshBar = () => {
    $("#argCount").textContent = `已标 ${Object.keys(state.marks).length}/${MAX} 处`;
    $("#argSubmit").disabled = Object.keys(state.marks).length < 2;
  };
  const showEditor = el => {
    sentsEl.querySelectorAll(".arg-editor").forEach(x => x.remove());
    if (!el) return;
    const i = +el.dataset.i;
    const mk = state.marks[i] || { type: "", why: "" };
    const ed = document.createElement("div");
    ed.className = "arg-editor";
    ed.innerHTML = `
      <div class="arg-tax-wrap">${tax.map(t =>
        `<span class="arg-tax pick ${mk.type === t ? "on" : ""}" data-t="${t}">${t}</span>`).join("")}</div>
      <textarea class="arg-ed-why" rows="2" maxlength="120" placeholder="（选填）一句话理由">${esc(mk.why)}</textarea>
      <div class="row">
        <button class="btn" data-act="del">取消标注</button>
        <button class="btn btn-primary" data-act="ok">确定</button>
      </div>`;
    el.after(ed);
    ed.onclick = e => {
      const chip = e.target.closest(".arg-tax.pick");
      if (chip) { ed.querySelectorAll(".arg-tax.pick").forEach(x => x.classList.toggle("on", x === chip)); return; }
      const act = e.target.closest("[data-act]");
      if (!act) return;
      if (act.dataset.act === "del") {
        delete state.marks[i];
        el.classList.remove("marked");
        el.querySelector(".arg-badge").style.display = "none";
        ed.remove(); refreshBar();
      } else {
        const on = ed.querySelector(".arg-tax.pick.on");
        if (!on) return toast("先选一个错误类型");
        state.marks[i] = { type: on.dataset.t, why: ed.querySelector(".arg-ed-why").value.trim() };
        el.classList.add("marked");
        const bg = el.querySelector(".arg-badge");
        bg.style.display = ""; bg.textContent = state.marks[i].type;
        ed.remove(); refreshBar();
      }
    };
  };
  sentsEl.onclick = e => {
    const el = e.target.closest(".arg-sent");
    if (!el) return;
    const i = +el.dataset.i;
    if (el.nextElementSibling && el.nextElementSibling.classList.contains("arg-editor")) return showEditor(null);
    if (i in state.marks) return showEditor(el);
    if (Object.keys(state.marks).length >= MAX) return toast(`最多标 ${MAX} 处`);
    showEditor(el);
  };
  $("#argSubmit").onclick = async () => {
    const btn = $("#argSubmit");
    btn.disabled = true; btn.textContent = "判分中…";
    const marks = Object.entries(state.marks).map(([s, v]) => ({ s: +s, type: v.type, why: v.why }));
    const withAi = marks.some(x => x.why);
    try {
      const r = await api("/api/argument/submit", { mid, marks, with_ai: !!withAi });
      const pct = r.score / r.max_score;
      sentsEl.querySelectorAll(".arg-sent").forEach(el => {
        const i = +el.dataset.i;
        const d = r.detail.find(x => x.s === i);
        const w = (r.wrong_sents || []).find(x => x.s === i);
        el.classList.remove("marked"); el.classList.add("graded");
        const bg = el.querySelector(".arg-badge"); bg.style.display = "";
        if (d && d.hit) { el.classList.add(d.type_hit ? "hit" : "half"); bg.textContent = d.got + "分"; }
        else if (d) { el.classList.add("missed"); bg.textContent = "漏标"; }
        else if (w) { el.classList.add("wrong"); bg.textContent = "误标"; }
        else bg.style.display = "none";
      });
      view.querySelector(".arg-submit-bar").style.display = "none";
      const rows = r.detail.map((d, k) => `
        <div class="card arg-flaw ${d.hit ? (d.type_hit ? "flaw-hit" : "flaw-half") : "flaw-miss"}">
          <b>第 ${k + 1} 处 · ${d.got ? `得 ${d.got} 分` : "0 分"}</b>
          <div class="arg-flaw-quote">「${esc(d.quote.slice(0, 40))}${d.quote.length > 40 ? "…" : ""}」</div>
          <div class="meta">标准：${esc(d.std_type)} ｜ 你：${d.user_type ? esc(d.user_type) : "未标注"}</div>
          <div class="arg-flaw-line">A：${esc(d.a)}</div>
          <div class="arg-flaw-line">B：${esc(d.b)}</div>
          ${r.ai_comments && r.ai_comments[k] ? `<div class="arg-ai-line">${UiIcon.html("chat", 13)}${esc(r.ai_comments[k])}</div>` : ""}
        </div>`).join("");
      $("#argResult").innerHTML = `
        <div class="card" style="text-align:center">
          <div class="arg-score-num">${r.score}<small>/${r.max_score}</small></div>
          <div class="meta">${pct >= 0.9 ? "论证评价已入门" : pct >= 0.6 ? "还需练标句子" : "先背熟 12 类错误"}</div>
          <button class="btn btn-primary btn-block" onclick="location.reload()">再练一次</button>
          <button class="btn btn-block" onclick="location.hash='#/argument'">返回列表</button>
        </div>
        <h3 class="sec-title">逐处解析</h3>${rows}`;
      Snd.pop();
    } catch (e) {
      toast("判分失败：" + ((e && e.message) || e));
      btn.disabled = false; btn.textContent = "交卷判分";
    }
  };
  refreshBar();
}

async function renderArgumentQuiz() {
  let stats = [];
  try { stats = (await api("/api/argument/overview")).quiz_type_stats || []; } catch (e) {}
  let perBatch = 10;
  let mode = "choice";

  const renderPicker = () => {
    view.innerHTML = `
      <div class="card" style="padding:14px">
        <div style="font-weight:600;margin-bottom:8px">① 题量</div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px">
          ${[5,10,15,20].map(n => `<button class="btn ${perBatch===n?'btn-primary':''}" data-n="${n}">${n}题</button>`).join("")}
        </div>
        <div style="font-weight:600;margin-bottom:8px">② 答题模式</div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px">
          <button class="btn ${mode==='choice'?'btn-primary':''}" data-mode="choice">选择（四选一）</button>
          <button class="btn ${mode==='recall'?'btn-primary':''}" data-mode="recall">默写（写类型名）</button>
        </div>
        <div style="font-weight:600;margin-bottom:8px">③ 类型</div>
        <div class="arg-type-chips">
          <button class="btn arg-type-chip arg-type-all active" data-type="">全部混合</button>
          ${stats.map(t => {
            const acc = t.done ? Math.round(t.right / t.done * 100) + "%" : "未练";
            return `<button class="btn arg-type-chip" data-type="${esc(t.type)}">${esc(t.type)}<small>${t.count}题</small></button>`;
          }).join("")}
        </div>
        <div style="color:var(--ink-3);font-size:calc(12px * var(--fs));margin-top:10px">共 ${stats.reduce((a,b)=>a+b.count,0)} 题</div>
      </div>`;
    $$("[data-n]").forEach(b => b.onclick = () => { perBatch = +b.dataset.n; renderPicker(); });
    $$("[data-mode]").forEach(b => b.onclick = () => { mode = b.dataset.mode; renderPicker(); });
    $$(".arg-type-chip").forEach(ch => ch.onclick = () => {
      $$(".arg-type-chip").forEach(x => x.classList.remove("active"));
      ch.classList.add("active");
      start(ch.dataset.type || null);
    });
  };

  const start = async (types) => {
    view.innerHTML = `<div class="card"><div class="meta">抽题中…</div></div>`;
    const draw = await api("/api/argument/quiz/draw", { n: perBatch, types: types || undefined });
    let idx = 0, right = 0;

    const showQ = () => {
      if (idx >= draw.items.length) {
        view.innerHTML = `
          <div class="card" style="text-align:center">
            <div class="arg-score-num">${right}<small>/${draw.items.length}</small></div>
            <div class="meta">${draw.note ? esc(draw.note) + "<br>" : ""}${right >= draw.items.length * 0.8 ? "语感很准，继续保持" : "把 10 类错误的典型例句再过一遍"}</div>
            <button class="btn btn-primary btn-block" id="argAgain">再来一组</button>
            <button class="btn btn-block" id="argChange">换类型</button>
            <button class="btn btn-block" onclick="location.hash='#/argument'">返回</button>
          </div>`;
        $("#argAgain").onclick = () => start(types);
        $("#argChange").onclick = () => renderArgumentQuiz();
        return;
      }
      const q = draw.items[idx];
      view.innerHTML = `
        <div class="card">
          <div class="meta">第 ${idx + 1}/${draw.items.length} 题 · ${esc(q.src)}${idx === 0 && draw.note ? ` · ${esc(draw.note)}` : ""} <span style="float:right;color:var(--ink-3)">${mode === "choice" ? "选择模式" : "默写模式"}</span></div>
          <blockquote class="arg-quote">${esc(q.quote)}</blockquote>
          ${mode === "choice" ? `
            <div class="arg-quiz-opts">
              ${q.options.map(o => `<button class="btn arg-opt" data-o="${esc(o)}">${esc(o)}</button>`).join("")}
            </div>` : `
            <div style="display:flex;gap:8px">
              <input type="text" id="argRecall" placeholder="输入错误类型，如：以偏概全" style="flex:1;padding:10px;border:1px solid var(--line);border-radius:8px;font-size:calc(15px * var(--fs))" autocomplete="off" />
              <button class="btn btn-primary" id="argRecallSub">提交</button>
            </div>
            <div style="font-size:calc(12px * var(--fs));color:var(--ink-3);margin-top:6px">10类：${ARG_TAX.join("、")}</div>
          `}
          <div class="arg-quiz-exp" style="display:none"></div>
        </div>`;

      const submit = (pick) => {
        $$(".arg-opt,#argRecall,#argRecallSub").forEach(x => x.disabled = true);
        api("/api/argument/quiz/check", { answers: [{ qid: q.qid, pick }] }).then(r => {
          const res = r.results[0];
          if (res.correct) { right++; Snd.pop(); }
          if (mode === "choice") {
            $$(".arg-opt").forEach(x => {
              if (x.dataset.o === res.pick) x.classList.add(res.correct ? "opt-ok" : "opt-no");
              if (x.dataset.o === res.answer) x.classList.add("opt-answer");
            });
          } else {
            const inp = $("#argRecall");
            inp.style.borderColor = res.correct ? "var(--bamboo,green)" : "var(--cinnabar,red)";
          }
          const exp = view.querySelector(".arg-quiz-exp");
          exp.style.display = "";
          exp.innerHTML = `
            <div class="${res.correct ? "arg-ok" : "arg-no"}">${res.correct ? "✓ 判断正确" : "✗ 你的答案：" + esc(res.pick || "（空）") + "　正确答案：" + esc(res.answer)}</div>
            <div class="arg-why">${esc(res.why)}</div>
            <button class="btn btn-primary btn-block" id="argQNext">${idx + 1 < draw.items.length ? "下一题" : "看结果"}</button>`;
          $("#argQNext").onclick = () => { idx++; showQ(); };
        });
      };
      if (mode === "choice") {
        $$(".arg-opt").forEach(b => b.onclick = () => submit(b.dataset.o));
      } else {
        const inp = $("#argRecall"); inp.focus();
        $("#argRecallSub").onclick = () => { const v = inp.value.trim(); if (v) submit(v); };
        inp.onkeydown = (e) => { if (e.key === "Enter") { const v = inp.value.trim(); if (v) submit(v); } };
      }
    };
    showQ();
  };
  renderPicker();
}

/* ---------- 申论综应方法论 ---------- */

/* =====================================================
   同材五问 · 地方专题工作区（移动，EXAM-P1-001）
===================================================== */
function mTopicSid() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") return window.crypto.randomUUID();
  return "s-" + Date.now() + "-" + Math.random().toString(36).slice(2, 10);
}
function mTopicTime(ts) {
  if (!ts) return "";
  const d = new Date(Number(ts) * 1000);
  return `${d.getMonth() + 1}-${d.getDate()} ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}
function mTopicGradeHtml(d) {
  const items = d.items || [];
  const snap = d.task_snapshot || {};
  const pending = Number(d.pending_full || 0) > 0;
  return `<div class="card m-topic-grade" data-gid="${d.grade_id}" style="border-left:3px solid var(--indigo)">
    <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap">
      <div><b>${esc(snap.title || d.question || "批改结果")}</b>
        <div class="meta" style="margin-top:4px">来源：${esc(d.source_label || "历史批改")}${d.checklist_version ? " · 清单 v" + esc(d.checklist_version) : ""}${d.material_version ? " · 材料 v" + esc(d.material_version) : ""} · #${esc(d.grade_id)}</div>
      </div>
      <div style="font-weight:700;color:var(--indigo)">${esc(d.score_display || (d.score + "/" + d.total))}</div>
    </div>
    ${d.replayed ? `<div class="meta" style="margin-top:6px">已恢复原批改（幂等，未重复入队）</div>` : ""}
    ${d.review_note ? `<div class="meta" style="margin-top:6px">复核说明：${esc(d.review_note)}</div>` : ""}
    ${pending ? `<div class="meta" style="margin-top:6px;color:var(--amber)">有 ${d.pending_full} 分引文待核，未计入已核得分；可核对原文后修订。</div>` : ""}
    ${d.answer ? `<details style="margin-top:6px"><summary class="meta">本次作答</summary><div style="white-space:pre-wrap;margin-top:4px">${esc(d.answer)}</div></details>` : ""}
    ${items.map(it => {
      const ev = it.evidence || {};
      const iid = it.item_id || it.id || "";
      const bad = it.status !== "命中";
      return `<div class="m-topic-item" data-item="${esc(iid)}">
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
          <b>${esc(it.name || iid)}</b><span class="tag" style="${it.pending ? "color:var(--amber)" : ""}">${esc(it.status || "")}</span>
          <span class="meta">${esc(it.score)}/${esc(it.full)}</span>
          ${it.capability ? `<span class="tag">${esc(it.capability)}</span>` : ""}
        </div>
        ${it.comment ? `<div class="meta" style="margin-top:3px">${esc(it.comment)}</div>` : ""}
        ${ev && (ev.quote || ev.reason) ? `<div class="meta" style="margin-top:3px">证据：${esc(ev.paragraph_label || ev.paragraph_id || "—")}${ev.located === false ? "（待核）" : ""}${ev.quote ? "「" + esc(ev.quote) + "」" : ""}${ev.located === false ? `<div style="color:var(--cinnabar)">${esc(ev.reason || "材料中未找到该引文")}</div>` : ""}</div>` : ""}
        ${it.proposed_quote ? `<div class="meta" style="margin-top:3px">模型原引文（保留待核）：${esc(it.proposed_quote)}</div>` : ""}
        ${it.answer_quote ? `<div class="meta" style="margin-top:3px">你的原答：${esc(it.answer_quote)}</div>` : ""}
        ${bad && it.missing_example ? `<div class="meta" style="margin-top:3px">可补写：${esc(it.missing_example)}</div>` : ""}
        <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:6px">
          ${ev && ev.paragraph_id ? `<button class="btn btn-sm m-topic-goto-para" data-pid="${esc(ev.paragraph_id)}">回到材料 ${esc(ev.paragraph_id)}</button>` : ""}
          ${bad ? `<button class="btn btn-sm m-topic-rewrite" data-item="${esc(iid)}">补写这句话</button>` : ""}
        </div>
      </div>`;
    }).join("")}
    ${d.reference_answer ? `<details style="margin-top:8px"><summary class="meta">参考作答（提交后可见）</summary><div style="white-space:pre-wrap;margin-top:4px">${esc(d.reference_answer)}</div></details>` : ""}
    ${d.weak_points && d.weak_points.length ? `<div class="meta" style="margin-top:6px">已入复习队列：${d.weak_points.map(w => esc(w.point_name || w.name || "")).join("、")}</div>` : ""}
    <div id="mTopicRewriteBox"></div>
  </div>`;
}
function bindMTopicGrade(root, handlers) {
  $$(".m-topic-goto-para", root).forEach(b => b.onclick = () => handlers.goto(b.dataset.pid));
  $$(".m-topic-rewrite", root).forEach(b => b.onclick = () => handlers.rewrite(b.dataset.item));
}
function openMTopicRewrite(root, current, itemId, onSubmit) {
  const box = root.querySelector("#mTopicRewriteBox");
  if (!box) return;
  const item = (current.items || []).find(i => String(i.item_id || i.id) === String(itemId)) || {};
  const docType = (current.task_snapshot || {}).doc_type || "";
  const oldText = current.answer || "";
  box.innerHTML = `<div class="card" style="margin-top:8px;border-left:3px solid var(--amber)">
    <b>补写这句话 · ${esc(item.name || itemId)}</b>
    <div class="meta" style="margin-top:4px">默认仅复核受影响项，其余沿用原判；原首答保留。${item.missing_example ? "可补：" + esc(item.missing_example) : ""}</div>
    <textarea id="mTopicRewriteText" rows="5" style="width:100%;margin:6px 0">${esc(oldText)}</textarea>
    <label class="meta" style="display:flex;gap:6px;align-items:center"><input type="checkbox" id="mTopicFullReview"> 修改涉及多段或文种，复核全文</label>
    <div id="mTopicRewriteMsg" class="meta" style="margin:6px 0"></div>
    <div style="display:flex;gap:8px;flex-wrap:wrap">
      <button class="btn btn-primary btn-sm" id="mTopicRewriteSubmit">提交补写并复核</button>
      <button class="btn btn-sm" id="mTopicRewriteCancel">取消</button>
    </div>
  </div>`;
  const ta = box.querySelector("#mTopicRewriteText");
  ta.oninput = () => {
    const now = ta.value;
    let p = 0;
    while (p < oldText.length && p < now.length && oldText[p] === now[p]) p++;
    let s = 0;
    while (s < oldText.length - p && s < now.length - p &&
           oldText[oldText.length - 1 - s] === now[now.length - 1 - s]) s++;
    const changed = Math.max(oldText.length - p - s, now.length - p - s);
    const big = changed > 80 || (/通知|公文|讲话|倡议|报告|公开信/.test(docType) && changed > 30);
    if (big) {
      box.querySelector("#mTopicFullReview").checked = true;
      box.querySelector("#mTopicRewriteMsg").textContent = "检测到修改可能影响多段或文种，已勾选复核全文；如只改这一句可取消。";
    }
  };
  box.querySelector("#mTopicRewriteCancel").onclick = () => { box.innerHTML = ""; };
  box.querySelector("#mTopicRewriteSubmit").onclick = async () => {
    const text = ta.value.trim();
    if (!text) { box.querySelector("#mTopicRewriteMsg").textContent = "补写内容不能为空"; return; }
    box.querySelector("#mTopicRewriteSubmit").disabled = true;
    box.querySelector("#mTopicRewriteMsg").textContent = "复核中…";
    try { await onSubmit(text, itemId, box.querySelector("#mTopicFullReview").checked); }
    catch (e) { box.querySelector("#mTopicRewriteMsg").textContent = "提交失败：" + e.message; box.querySelector("#mTopicRewriteSubmit").disabled = false; }
  };
}

async function renderTopics(taskId) {
  const data = await api("/api/topics");
  const topics = data.topics || [];
  const allTasks = [];
  topics.forEach(t => { (t.tasks || []).forEach(k => allTasks.push(Object.assign({}, k, { topic: t }))); });
  if (!taskId) {
    view.innerHTML = `
      <div class="page-head">
        <h2>同材五问 · 地方专题</h2>
        <p class="muted">原创模拟材料（非官方真题）· 审校 ${esc(data.review_date || "")}</p>
      </div>
      <div class="card" style="border-left:3px solid var(--amber)">
        <b>原创模拟 · 编辑评审</b>
        <div class="meta" style="margin-top:4px">独立目录与来源标识，不与真题库混算；主攻/第二目标卷别任务优先排序，切换角色自动保存草稿。</div>
      </div>
      ${topics.map(t => `
        <div class="card" style="margin-top:10px">
          <b>${esc(t.title)}</b>
          <div class="meta" style="margin-top:4px">${esc(t.summary || "")}</div>
          <div class="meta" style="margin-top:4px">材料 v${esc(t.material.version)} · 草稿 ${t.progress.drafts} · 作答 ${t.progress.submissions}</div>
          <div class="m-topic-chips" style="margin-top:8px">
            ${(t.tasks || []).map(k => `<a href="#/topics/${encodeURIComponent(k.id)}">${esc(k.code)} ${esc(k.title)} · ${esc(k.target_name)}${k.draft ? " · 草稿" : ""}</a>`).join("")}
          </div>
        </div>`).join("")}`;
    return;
  }
  const task = allTasks.find(x => x.id === taskId);
  if (!task) {
    view.innerHTML = `<div class="card"><b>任务不存在</b><div style="margin-top:8px"><a class="btn btn-primary btn-sm" href="#/topics">返回专题列表</a></div></div>`;
    return;
  }
  const topic = task.topic;
  const [dr, hist] = await Promise.all([
    api("/api/topics/drafts/" + encodeURIComponent(taskId)),
    api("/api/topics/history?task_id=" + encodeURIComponent(taskId)),
  ]);
  const draft = dr.draft || {};
  let selectedPara = draft.selected_paragraph || "";
  let activePanel = draft.panel || "answer";
  let pendingSid = "";
  let currentGrade = null;
  let saveTimer = null;

  view.innerHTML = `
    <div class="page-head">
      <h2>${esc(task.code)} ${esc(task.title)}</h2>
      <p class="muted">${esc(topic.title)} · ${esc(task.target_name)} · ${esc(task.role)} · ${esc(task.doc_type)} · 限 ${esc(task.limit)} 字</p>
    </div>
    <div class="m-topic-chips" id="mTopicTasks" style="margin-bottom:8px">
      ${(topic.tasks || []).map(k => `<a class="${k.id === task.id ? "on" : ""}" href="#/topics/${encodeURIComponent(k.id)}">${esc(k.code)} ${esc(k.title)}</a>`).join("")}
    </div>
    <div class="card">
      <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap">
        <b>${esc(task.code)} · ${esc(task.title)}</b>
        <span class="meta" id="mTopicSaveState">${draft.updated_at ? "草稿已恢复 · " + mTopicTime(draft.updated_at) : "未保存草稿"}</span>
      </div>
      <div class="meta" style="margin-top:4px">${esc(task.target_name)} · ${esc(task.role)} · ${esc(task.doc_type)} · 清单 v${esc(task.checklist_version)} · 原创模拟</div>
      <div class="tab-strip" id="mTopicTabs" style="margin-top:8px">
        <span class="tab-chip" data-tab="material">材料</span>
        <span class="tab-chip on" data-tab="answer">作答</span>
        <span class="tab-chip" data-tab="result">批改</span>
      </div>
    </div>
    <div id="mTopicMaterialPanel" class="card" style="display:none">
      <b>材料 · ${esc(topic.material.title)}</b>
      <div class="meta" style="margin:4px 0 8px">材料 v${esc(topic.material.version)} · 原创模拟 · ${esc(topic.summary || "")}</div>
      ${(topic.material.paragraphs || []).map(p => `<div class="m-topic-para ${p.id === selectedPara ? "active" : ""}" id="mTopicPara-${esc(p.id)}" data-pid="${esc(p.id)}">
        <span class="tag">${esc(p.label || p.id)}</span>
        <div style="margin-top:4px;white-space:pre-wrap">${esc(p.text)}</div>
      </div>`).join("")}
    </div>
    <div id="mTopicAnswerPanel" class="card">
      <div style="line-height:1.8"><b>题目</b>：${esc(task.question)}</div>
      <textarea id="mTopicAnswer" rows="9" placeholder="在此作答；切换任务或角色会自动保存草稿" style="width:100%;margin-top:8px;line-height:1.8">${esc(draft.content || "")}</textarea>
      <div style="display:flex;justify-content:space-between;gap:8px;margin-top:4px">
        <span class="meta" id="mTopicCount">0 字</span>
        <span class="meta">提交前隐藏参考</span>
      </div>
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:8px">
        <button class="btn btn-primary btn-sm" id="mTopicGrade">提交批改</button>
        <button class="btn btn-sm" id="mTopicSelfEval">离线清单自评</button>
        <button class="btn btn-sm" id="mTopicSave">保存草稿</button>
        <button class="btn btn-sm" id="mTopicLast" ${task.last_submission ? "" : "disabled"}>查看上次作答</button>
      </div>
      <div id="mTopicSelfBox" style="display:none;margin-top:8px"></div>
    </div>
    <div id="mTopicResultPanel" class="card" style="display:none">
      <div id="mTopicResult"></div>
      <div style="margin-top:10px"><b>本题历史批改</b><div class="meta">点击按当时版本快照回放</div><div id="mTopicHistory" style="margin-top:6px"></div></div>
    </div>`;

  const matPanel = $("#mTopicMaterialPanel");
  const ansPanel = $("#mTopicAnswerPanel");
  const resPanel = $("#mTopicResultPanel");
  const ans = $("#mTopicAnswer");
  const stateEl = $("#mTopicSaveState");
  const countEl = $("#mTopicCount");
  const resultEl = $("#mTopicResult");
  const histEl = $("#mTopicHistory");

  function countWords() {
    countEl.textContent = (ans.value || "").replace(/\s/g, "").length + " 字";
  }
  function draftPayload() {
    return {
      task_id: taskId, topic_id: topic.id,
      content: ans.value || "", cursor_pos: ans.selectionStart || 0,
      selected_paragraph: selectedPara, panel: activePanel,
      scroll: { material: matPanel.scrollTop || 0, answer: ans.scrollTop || 0, page: window.scrollY || 0 },
    };
  }
  async function saveDraft(force) {
    if (!force && !ans.value && !selectedPara) return;
    try {
      await api("/api/topics/drafts", draftPayload());
      stateEl.textContent = "草稿已保存 · " + new Date().toLocaleTimeString("zh-CN", { hour12: false });
    } catch (e) { stateEl.textContent = "草稿保存失败：" + e.message; }
  }
  function scheduleSave() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => saveDraft(false), 600);
  }
  function selectPara(pid, doScroll) {
    selectedPara = pid;
    $$(".m-topic-para", matPanel).forEach(el => el.classList.toggle("active", el.dataset.pid === pid));
    const el = $("#mTopicPara-" + pid);
    if (doScroll && el) el.scrollIntoView({ block: "center", behavior: "smooth" });
  }
  function setPanel(panel) {
    activePanel = panel;
    $$("#mTopicTabs .tab-chip").forEach(x => x.classList.toggle("on", x.dataset.tab === panel));
    matPanel.style.display = panel === "material" ? "" : "none";
    ansPanel.style.display = panel === "answer" ? "" : "none";
    resPanel.style.display = panel === "result" ? "" : "none";
  }
  function gotoPara(pid) {
    setPanel("material");
    selectPara(pid, true);
    scheduleSave();
  }
  function renderHistory() {
    const rows = hist.items || [];
    histEl.innerHTML = rows.length ? rows.map(r => `<div class="m-topic-hist" data-gid="${r.grade_id}" style="padding:6px 0;border-bottom:1px dashed var(--line);display:flex;justify-content:space-between;gap:8px">
      <span>#${esc(r.grade_id)} · ${esc(r.score_display || (r.score + "/" + r.total_score))} · ${esc(r.source_label || "")}</span><span class="meta">${mTopicTime(r.created_at)} →</span>
    </div>`).join("") : `<div class="meta">还没有批改记录</div>`;
    $$(".m-topic-hist", histEl).forEach(el => el.onclick = async () => {
      try { showGrade(await api("/api/topics/grades/" + el.dataset.gid), true); }
      catch (e) { toast("回放失败：" + e.message); }
    });
  }
  function showGrade(d, isReplay) {
    currentGrade = d;
    resultEl.innerHTML = mTopicGradeHtml(d);
    bindMTopicGrade(resultEl, {
      goto: gotoPara,
      rewrite: itemId => openMTopicRewrite(resultEl, currentGrade, itemId, submitRevision),
    });
    if (!isReplay) {
      const item = { grade_id: d.grade_id, score: d.score, total_score: d.total, source_label: d.source_label, created_at: d.created_at };
      hist.items = [item].concat((hist.items || []).filter(x => x.grade_id !== d.grade_id));
      renderHistory();
    }
    setPanel("result");
    resPanel.scrollIntoView({ block: "start" });
  }
  async function submitGrade(mode, selfItems) {
    const answer = (ans.value || "").trim();
    if (!answer) { toast("请先作答"); return; }
    if (!pendingSid) pendingSid = mTopicSid();
    const btn = $("#mTopicGrade");
    if (btn) btn.disabled = true;
    try {
      const payload = { task_id: taskId, answer, submission_id: pendingSid, mode: mode || "local", hint_used: false };
      if (selfItems) payload.self_items = selfItems;
      const d = await api("/api/topics/grade", payload);
      pendingSid = "";
      if (!d.ok) throw new Error(d.error || "批改失败");
      showGrade(d, false);
    } catch (e) { toast("提交失败（保留提交编号可重试）：" + e.message); }
    finally { if (btn) btn.disabled = false; }
  }
  async function submitRevision(text, itemId, fullReview) {
    const d = await api("/api/topics/grade", {
      task_id: taskId, answer: text, submission_id: mTopicSid(),
      parent_submission_id: currentGrade.submission_id,
      revised_item_id: itemId, force_full_review: !!fullReview,
    });
    if (!d.ok) throw new Error(d.error || "复核失败");
    ans.value = text;
    countWords();
    scheduleSave();
    showGrade(d, false);
  }
  function openSelfBox() {
    const box = $("#mTopicSelfBox");
    if (!box) return;
    box.style.display = "block";
    box.innerHTML = `<div style="border-top:1px dashed var(--line);padding-top:8px">
      <b>离线清单自评</b>
      <div class="meta" style="margin:4px 0 6px">按清单勾选；提交后来源标为「离线清单自评」，可回看。</div>
      ${(task.items || []).map(it => `<label style="display:flex;justify-content:space-between;gap:8px;align-items:center;padding:4px 0">
        <span style="font-size:calc(13px * var(--fs))">${esc(it.name)} <span class="meta">（${esc(it.full)} 分）</span></span>
        <select class="m-topic-self-item" data-id="${esc(it.id)}" style="min-width:100px">
          <option value="命中">命中</option><option value="部分命中">部分命中</option><option value="缺失" selected>缺失</option>
        </select>
      </label>`).join("")}
      <button class="btn btn-primary btn-sm" id="mTopicSelfSubmit" style="margin-top:6px">提交自评</button>
    </div>`;
    box.querySelector("#mTopicSelfSubmit").onclick = () => {
      const map = {};
      $$(".m-topic-self-item", box).forEach(s => { map[s.dataset.id] = s.value; });
      submitGrade("self_eval", map);
    };
  }

  ans.value = draft.content || "";
  countWords();
  if (selectedPara) selectPara(selectedPara, false);
  if (draft.cursor_pos) {
    const pos = Math.min(Number(draft.cursor_pos) || 0, ans.value.length);
    try { ans.setSelectionRange(pos, pos); } catch (e) {}
  }
  setPanel(activePanel || "answer");
  requestAnimationFrame(() => {
    if (draft.scroll) {
      if (draft.scroll.material) matPanel.scrollTop = Number(draft.scroll.material) || 0;
      if (draft.scroll.answer) ans.scrollTop = Number(draft.scroll.answer) || 0;
      if (draft.scroll.page) window.scrollTo(0, Number(draft.scroll.page) || 0);
    }
  });
  ans.addEventListener("input", () => { countWords(); scheduleSave(); });
  ans.addEventListener("keyup", scheduleSave);
  ans.addEventListener("blur", () => saveDraft(true));
  $$(".m-topic-para", matPanel).forEach(el => el.onclick = () => { selectPara(el.dataset.pid, false); scheduleSave(); });
  $$("#mTopicTabs .tab-chip").forEach(t => t.onclick = () => { setPanel(t.dataset.tab); scheduleSave(true); });
  $("#mTopicSave").onclick = () => saveDraft(true);
  $("#mTopicGrade").onclick = () => submitGrade("local");
  $("#mTopicSelfEval").onclick = openSelfBox;
  $("#mTopicLast").onclick = async () => {
    if (!task.last_submission || !task.last_submission.grade_id) return;
    try { showGrade(await api("/api/topics/grades/" + task.last_submission.grade_id), true); }
    catch (e) { toast("读取失败：" + e.message); }
  };
  $("#mTopicTasks").addEventListener("click", async e => {
    const a = e.target.closest("a");
    if (!a) return;
    e.preventDefault();
    clearTimeout(saveTimer);
    await saveDraft(true);
    location.hash = a.getAttribute("href");
  });
  renderHistory();
}

async function renderEssay() {
  const k = await api("/api/knowledge/essay");
  let cur = Object.keys(k)[0];
  view.innerHTML = `
    <div class="page-head">
      <h2>申论 · 综应方法论</h2>
      <p class="muted">题型拆解与提分要点 · 主观题的本质是「从材料找点、按题干组装」</p>
      <div style="margin-top:8px"><a class="btn btn-primary btn-sm" href="#/topics">同材五问 · 地方专题 →</a></div>
    </div>
    <div class="tab-strip" id="essayTabs"></div>
    <div id="essayBody"></div>`;

  const tabs = $("#essayTabs");
  tabs.innerHTML = Object.entries(k).map(([key, v]) =>
    `<span class="tab-chip${key === cur ? " on" : ""}" data-k="${key}">${esc(v.name)}</span>`).join("");

  function draw() {
    const v = k[cur];
    $("#essayBody").innerHTML = `
      <div class="card intro-card">
        <b>总体思路</b>
        <p class="muted intro-p">${esc(v.intro)}</p>
      </div>
      ${v.sections.map(sec => `
      <div class="card">
        <h3 class="sec">${esc(sec.title)}</h3>
        <ul class="md-list">
          ${sec.points.map(p => `<li>${esc(p)}</li>`).join("")}
        </ul>
      </div>`).join("")}`;
  }
  draw();
  $$("#essayTabs .tab-chip").forEach(t => t.onclick = () => {
    cur = t.dataset.k;
    $$("#essayTabs .tab-chip").forEach(x => x.classList.toggle("on", x === t));
    draw();
  });
}

/* ---------- 科技文献阅读 ---------- */

async function renderWenxian() {
  const STEPS = [
    ["① 先看题目，再读材料", "带着问题读，圈出题干关键词（专有名词、数字、否定词、因果词），回原文定位"],
    ["② 选项与原文逐字比对", "重点盯：范围（部分/全部）、时态（已然/未然）、模态（可能/必然）、因果方向"],
    ["③ 概括题：分层摘要点", "按段落逻辑分层，每层提炼一个要点，保留关键词、去掉例子数据，注意字数"],
    ["④ 论证评价：拆三要素", "找论点（结论）、论据（数据/事实）、论证方式，判断是哪类错误再下笔"],
  ];
  const ERR_TYPES = [
    ["偷换概念", "把相似概念等同（如“沉积”换成“侵蚀”）"],
    ["以偏概全", "用部分/个例推出全称结论"],
    ["绝对化表述", "把“可能、有助于”说成“必然、完全”"],
    ["混淆时态", "把推测/计划说成已实现"],
    ["强加因果", "先后发生或相关不等于因果"],
    ["因果倒置", "把原因和结果颠倒"],
    ["无中生有", "选项信息原文根本没有"],
    ["论据不充分", "样本太少/不具代表性就下结论"],
  ];
  view.innerHTML = `
    <div class="page-head">
      <h2>综应C类 · 科技文献阅读</h2>
      <p class="muted">《综合应用能力C类》第一大题（通常 50 分）：客观选择 + 概括 + 论证</p>
    </div>
    <div class="card">
      <div class="wx-cfg">
        <span>题量
          <select id="wxN"><option>5</option><option selected>8</option><option>10</option></select>
        </span>
        <button class="btn btn-primary" id="wxStart">开始练习</button>
      </div>
      <p class="muted wx-hint">练习为客观选择题（文意理解+论证评价），做完可看逐题解析；概括题请在「AI批改」页选“文献阅读”题型提交</p>
    </div>
    <div class="card">
      <h3 class="sec">作答四步法</h3>
      ${STEPS.map(s => `
      <div class="wx-step">
        <b>${esc(s[0])}</b>
        <p class="muted">${esc(s[1])}</p>
      </div>`).join("")}
    </div>
    <div class="card">
      <h3 class="sec">论证评价 · 八类常见错误</h3>
      ${ERR_TYPES.map(e => `
      <div class="wx-err"><b>${esc(e[0])}</b><span class="muted">${esc(e[1])}</span></div>`).join("")}
    </div>`;

  $("#wxStart").onclick = async () => {
    const btn = $("#wxStart");
    btn.disabled = true; btn.textContent = "抽题中…";
    try {
      const r = await api("/api/paper", {
        module: "综合分析", kaodian: "科技文献阅读",
        n: +$("#wxN").value,
      });
      if (!r.ids.length) { toast("题库暂无该考点题目"); return; }
      runPaper(r.ids, { title: "科技文献阅读" });
    } catch (e) {
      toast(e.message);
    } finally {
      btn.disabled = false; btn.textContent = "开始练习";
    }
  };
}

/* ---------- 半月时政 ---------- */

async function renderShizheng() {
  let r = await api("/api/shizheng");
  view.innerHTML = `
    <div class="page-head">
      <h2>时政常识</h2>
      <p class="muted">近半年 12 期半月时政 · 已生成 ${r.items.length} 期 · 点击缺失期次可生成</p>
    </div>
    <div id="szBody"></div>`;
  const body = $("#szBody");
  let busy = false;

  function draw() {
    const generated = r.items.length ? r.items.map(it => `
      <div class="card sz-card">
        <details ${it.period === r.current ? "open" : ""}>
          <summary class="sz-sum">
            ${it.period === r.current ? "🔴 当前期：" : ""}${esc(it.period)}
            <span class="muted sz-date">${new Date(it.created_at * 1000).toLocaleDateString("zh-CN")}</span>
          </summary>
          <div class="md-body sz-content">${md(it.content)}</div>
          <div class="sz-steps">
            <span class="sz-step on">① 阅读摘要</span><span class="sz-step-arrow">→</span>
            <span class="sz-step">② 自测 10 题</span><span class="sz-step-arrow">→</span>
            <span class="sz-step">③ 错题进错题本</span>
          </div>
          <button class="btn btn-sm sz-quiz-btn" data-p="${esc(it.period)}">${UiIcon.html("pen", 14)}开始自测</button>
          <div class="sz-quiz-box" data-p="${esc(it.period)}"></div>
        </details>
      </div>`).join("") : "";
    const missing = (r.missing_periods || []).filter(p => p !== r.current);
    const missingHtml = missing.length ? `
      <div class="card">
        <h3 class="sec">缺失期次 —— 点击生成</h3>
        <div class="sz-chips">
          ${missing.map(p => `<button class="btn btn-sm sz-gen-btn" data-p="${esc(p)}">${esc(p)}</button>`).join("")}
        </div>
      </div>` : "";
    const curHtml = `
      <div class="card" id="szCur">
        <h3 class="sec">🔴 ${esc(r.current)}</h3>
        ${r.current_exists
          ? `<button class="btn btn-sm sz-open-btn">展开本期内容</button>`
          : `<p class="muted">本期尚未生成（约需 1 分钟）</p>
             <button class="btn btn-primary btn-block sz-cur-btn">立即生成本期</button>`}
      </div>`;
    // 建议7：一期都没生成时给明确空状态（与桌面端对称），避免只剩几排按钮的「疑似坏了」
    const emptyHtml = r.items.length ? "" : emptyState(
      "时政内容尚未生成",
      `还没有任何已生成的时政期次（近半年共 ${(r.missing_periods || []).length} 期可生成）。<br>点下方期次即可生成；生成需要先在「设置」里配置 DeepSeek API Key。`,
      [["去设置填 Key", "#/settings"], ["先去题库刷题", "#/paper"]]);
    body.innerHTML = emptyHtml + curHtml + missingHtml + generated;
    bind();
  }

  async function generatePeriod(p, btn) {
    if (busy) return;
    busy = true;
    const old = btn.textContent;
    btn.disabled = true; btn.textContent = "生成中…";
    try {
      const g = await api("/api/shizheng/generate", { period: p });
      if (!g.ok) { toast(g.error || "生成失败"); btn.textContent = old + "（失败）"; return; }
      r = await api("/api/shizheng");
      draw();
    } catch (e) {
      toast(e.message);
      btn.disabled = false; btn.textContent = old;
    } finally {
      busy = false;
    }
  }

  function bind() {
    const curBtn = $(".sz-cur-btn");
    if (curBtn) curBtn.onclick = () => generatePeriod(r.current, curBtn);
    const openBtn = $(".sz-open-btn");
    if (openBtn) openBtn.onclick = () => {
      const d = body.querySelector(".sz-card details");
      if (d) d.open = true;
    };
    $$(".sz-gen-btn", body).forEach(b => b.onclick = () => generatePeriod(b.dataset.p, b));

    $$(".sz-quiz-btn", body).forEach(btn => {
      btn.onclick = async () => {
        const p = btn.dataset.p;
        const box = body.querySelector(`.sz-quiz-box[data-p="${CSS.escape(p)}"]`);
        if (!box) return;
        btn.disabled = true; btn.textContent = "加载自测题…";
        try {
          const g = await api("/api/shizheng/quiz", { period: p });
          if (!g.ok) { btn.disabled = false; btn.textContent = "自测 10 题"; return toast(g.error); }
          if (!box.innerHTML) renderQuiz(box, g.items);
          btn.textContent = "已加载自测题";
        } catch (e) {
          btn.disabled = false; btn.textContent = "自测 10 题";
          toast(e.message);
        }
      };
    });
  }

  function renderQuiz(box, qs) {
    let right = 0, answered = 0;
    box.innerHTML = `<div class="szq-head">时政自测（${qs.length} 题 · 点选项即判分）</div>` +
      qs.map((q, qi) => `
      <div class="szq" data-qi="${qi}">
        <div class="szq-q">${qi + 1}. ${esc(q.q)}</div>
        <div class="szq-opts">
          ${q.options.map((o, oi) =>
            `<button class="btn btn-sm szq-opt" data-k="${o.trim()[0] || String.fromCharCode(65 + oi)}">${esc(o)}</button>`).join("")}
        </div>
        <div class="szq-note" hidden></div>
      </div>`).join("") +
      `<div class="szq-score"></div>`;
    $$(".szq", box).forEach(el => {
      const q = qs[+el.dataset.qi];
      let done = false;
      $$(".szq-opt", el).forEach(ob => {
        ob.onclick = () => {
          if (done) return;
          done = true; answered++;
          const k = ob.dataset.k;
          const ok = k.toUpperCase() === String(q.answer).trim().toUpperCase();
          if (ok) { ob.classList.add("opt-right"); right++; }
          else {
            ob.classList.add("opt-wrong");
            const corr = $$(".szq-opt", el).find(
              x => x.dataset.k.toUpperCase() === String(q.answer).trim().toUpperCase());
            corr && corr.classList.add("opt-right");
          }
          $$(".szq-opt", el).forEach(x => (x.disabled = true));
          const note = $(".szq-note", el);
          note.hidden = false;
          note.textContent = `正确答案：${q.answer}${q.note ? " · " + q.note : ""}`;
          box.querySelector(".szq-score").textContent =
            `已答 ${answered}/${qs.length} · 答对 ${right}`;
        };
      });
    });
  }

  draw();
}

/* ---------- AI 批改 ---------- */

const M_GRADE_ST = {
  "命中": ["hit", "✅ 命中"],
  "部分命中": ["part", "🟡 部分命中"],
  "缺失": ["miss", "❌ 缺失"],
};

function mGradeRing(score, total) {
  const r = 30, c = 2 * Math.PI * r;
  const pct = total > 0 ? Math.max(0, Math.min(1, score / total)) : 0;
  const color = pct >= 0.8 ? "var(--green)" : pct >= 0.6 ? "var(--amber)" : "var(--cinnabar)";
  return `<svg class="gr-ring" width="72" height="72" viewBox="0 0 72 72">
    <circle cx="36" cy="36" r="${r}" fill="none" stroke="var(--line)" stroke-width="6"/>
    <circle cx="36" cy="36" r="${r}" fill="none" stroke="${color}" stroke-width="6"
      stroke-linecap="round" stroke-dasharray="${(c * pct).toFixed(1)} ${c.toFixed(1)}"
      transform="rotate(-90 36 36)"/>
    <text x="36" y="41" text-anchor="middle" style="font-size:calc(15px * var(--fs))" font-weight="700" fill="${color}">${Math.round(pct * 100)}%</text>
  </svg>`;
}

const M_GRADE_ORIGIN = {
  exam_bank: "真题库（固定子项）",
  ai_generated: "AI 自拟",
  user: "你提供的参考答案",
};

function mGradeResultHtml(d, total, origin, exam) {
  const score = Number(d.score || 0);
  const pts = d.points || [], dims = d.dims || [];
  const hit = pts.filter(p => p.status === "命中").length;
  const part = pts.filter(p => p.status === "部分命中").length;
  const miss = pts.filter(p => p.status === "缺失").length;
  const originTxt = M_GRADE_ORIGIN[origin] || "";
  const examTxt = exam && exam.exam_full_name
    ? `（${exam.exam_full_name}${exam.q_no ? ` 第 ${exam.q_no} 题` : ""}）` : "";

  const card = `<div class="gr-score">
    ${mGradeRing(score, total)}
    <div style="flex:1;min-width:0">
      <div class="gr-score-num">${score} <span>/ ${total} 分</span></div>
      ${d.level ? `<div class="gr-level">${esc(d.level)}</div>` : ""}
      ${d.summary ? `<div class="gr-summary">${esc(d.summary)}</div>` : ""}
      ${pts.length ? `<div class="gr-trend-legend">要点 ${pts.length} 个：命中 ${hit} · 部分 ${part} · 缺失 ${miss}</div>` : ""}
      ${originTxt ? `<div style="color:var(--ink-3);font-size:calc(12px * var(--fs));margin-top:4px">采分点来源：${originTxt}${esc(examTxt)}</div>` : ""}
    </div>
  </div>`;

  const table = pts.length ? `<div class="gr-sec">要点命中表</div>
    <table class="gr-table">
      <thead><tr><th style="width:26%">得分点</th><th style="width:18%">状态</th><th style="width:14%">得分</th><th>评语</th></tr></thead>
      <tbody>${pts.map(p => {
        const [cls, txt] = M_GRADE_ST[p.status] || M_GRADE_ST["缺失"];
        return `<tr class="gr-tr-${cls}">
          <td>${esc(p.name)}</td>
          <td class="gr-st gr-st-${cls}">${txt}</td>
          <td>${p.score}${p.full ? ` / ${p.full}` : ""}</td>
          <td>${esc(p.comment || "")}${p.evidence ? `<span class="gr-ev">依据：${esc(p.evidence)}</span>` : ""}</td>
        </tr>`;
      }).join("")}</tbody>
    </table>` : "";

  const dimsHtml = dims.length ? `<div class="gr-sec">四维评分</div>
    <div class="gr-dims">${dims.map(dd => {
      const full = dd.full || 0;
      const pct = full > 0 ? Math.max(0, Math.min(100, Math.round(dd.score / full * 100))) : 0;
      const color = pct >= 80 ? "var(--green)" : pct >= 60 ? "var(--amber)" : "var(--cinnabar)";
      return `<div class="gr-dim">
        <span class="gr-dim-name">${esc(dd.name)}</span>
        <span class="gr-dim-bar"><i style="width:${pct}%;background:${color}"></i></span>
        <span class="gr-dim-num">${dd.score}${full ? ` / ${full}` : ""}</span>
        ${dd.comment ? `<span class="gr-dim-cmt">${esc(dd.comment)}</span>` : ""}
      </div>`;
    }).join("")}</div>` : "";

  const prob = (d.problems && d.problems.length)
    ? `<div class="gr-sec">主要问题</div><ol class="gr-ol">${d.problems.map(x => `<li>${esc(x)}</li>`).join("")}</ol>` : "";
  const sug = (d.suggestions && d.suggestions.length)
    ? `<div class="gr-sec">修改建议</div><ol class="gr-ol">${d.suggestions.map(x => `<li>${esc(x)}</li>`).join("")}</ol>` : "";
  const rw = (d.rewrite && d.rewrite.revised) ? `<div class="gr-sec">修改示范</div>
    <div class="gr-rw">
      ${d.rewrite.original ? `<div class="gr-rw-old">${esc(d.rewrite.original)}</div>` : ""}
      <div class="gr-rw-new">${esc(d.rewrite.revised)}</div>
      ${d.rewrite.note ? `<div class="gr-rw-note">${esc(d.rewrite.note)}</div>` : ""}
    </div>` : "";

  return card + table + dimsHtml + prob + sug + rw;
}

function mTrendSvg(items) {
  if (!items || !items.length) {
    return `<p class="muted">暂无批改记录，完成一次批改后这里会显示提分曲线</p>`;
  }
  const W = 320, H = 130, PL = 34, PR = 12, PT = 12, PB = 22;
  const iw = W - PL - PR, ih = H - PT - PB, n = items.length;
  const X = i => PL + (n === 1 ? iw / 2 : iw * i / (n - 1));
  const Y = r => PT + ih * (1 - Math.max(0, Math.min(1, r)));
  const pts = items.map((it, i) => [X(i), Y(it.rate)]);
  const line = pts.map(p => `${p[0].toFixed(1)},${p[1].toFixed(1)}`).join(" ");
  const area = `${PL},${PT + ih} ${line} ${(PL + iw).toFixed(1)},${PT + ih}`;
  const grid = [0, 0.5, 1].map(r => {
    const y = Y(r).toFixed(1);
    return `<line x1="${PL}" y1="${y}" x2="${PL + iw}" y2="${y}" stroke="var(--line-soft)" stroke-width="1"/>
      <text x="${PL - 5}" y="${(+y + 3).toFixed(1)}" text-anchor="end" style="font-size:calc(9px * var(--fs))" fill="var(--ink-3)">${Math.round(r * 100)}%</text>`;
  }).join("");
  const dots = pts.map((p, i) => `<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="2.5" fill="#fff" stroke="var(--cinnabar)" stroke-width="1.6"><title>${items[i].score}/${items[i].total}（${Math.round(items[i].rate * 100)}%）</title></circle>`).join("");
  const first = items[0], last = items[n - 1];
  const delta = Math.round((last.rate - first.rate) * 100);
  const dtxt = n < 2 ? "" : (delta >= 0 ? `较首次提升 ${delta} 个百分点` : `较首次下降 ${Math.abs(delta)} 个百分点`);
  return `<svg viewBox="0 0 ${W} ${H}" width="100%">
    ${grid}
    <polygon points="${area}" fill="rgba(140,43,33,.10)"/>
    <polyline points="${line}" fill="none" stroke="var(--cinnabar)" stroke-width="1.8" stroke-linejoin="round"/>
    ${dots}
  </svg>
  <div class="gr-trend-legend">共 ${n} 次批改${dtxt ? " · " + dtxt : ""}</div>`;
}

// ---- 附件导入（AI 答疑与申论批改共用，与桌面同构）----

function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result);
    r.onerror = () => reject(new Error("读取文件失败"));
    r.readAsDataURL(file);
  });
}

// 解析一律走后端：手机端没有 pymupdf/docx，前端解不了，双端共用同一份实现
async function extractFileText(file) {
  const dataUrl = await readFileAsDataUrl(file);
  const r = await fetch("/api/file/extract", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name: file.name, data_url: dataUrl }),
  });
  if (!r.ok) {
    let msg = "解析失败";
    try { msg = (await r.json()).detail || msg; } catch {}
    throw new Error(msg);
  }
  return r.json();
}

// 手机拍的照原图动辄 4-6 MB，压到 1024px 再发
function compressImageFile(file, maxW = 1024) {
  return new Promise(resolve => {
    const reader = new FileReader();
    reader.onerror = () => resolve("");
    reader.onload = e => {
      const img = new Image();
      img.onerror = () => resolve("");
      img.onload = () => {
        let w = img.width, h = img.height;
        if (w > maxW) { h = h * maxW / w; w = maxW; }
        const canvas = document.createElement("canvas");
        canvas.width = w; canvas.height = h;
        canvas.getContext("2d").drawImage(img, 0, 0, w, h);
        resolve(canvas.toDataURL("image/jpeg", 0.8));
      };
      img.src = e.target.result;
    };
    reader.readAsDataURL(file);
  });
}

// 把「📎 导入文件 / 📷 图片识别」接到对应输入框：结果是**追加**，不覆盖已打内容
function bindAttachBars(root) {
  $$(".attach-bar", root || document).forEach(bar => {
    if (bar.dataset.bound) return;
    bar.dataset.bound = "1";
    const target = document.getElementById(bar.dataset.target);
    if (!target) return;
    const hint = bar.querySelector(".attach-hint");
    const baseHint = hint ? hint.textContent : "";
    const ocrMode = bar.dataset.ocr || "general";
    const setHint = t => { if (hint) hint.textContent = t; };

    const append = text => {
      const cur = target.value;
      target.value = (cur.trim() ? cur.replace(/\s+$/, "") + "\n\n" : "") + text;
      target.dispatchEvent(new Event("input", { bubbles: true }));
      target.scrollTop = target.scrollHeight;
    };

    const pick = (accept, capture, onPick) => {
      const inp = document.createElement("input");
      inp.type = "file";
      inp.accept = accept;
      if (capture) inp.capture = capture;
      inp.style.display = "none";
      document.body.appendChild(inp);
      inp.onchange = async () => {
        const f = (inp.files || [])[0];
        inp.remove();
        if (f) await onPick(f);
      };
      inp.click();
    };

    bar.querySelectorAll(".attach-btn").forEach(btn => {
      btn.onclick = async () => {
        if (btn.dataset.busy) return;
        if (btn.dataset.mode === "file") {
          pick(".txt,.text,.md,.markdown,.csv,.json,.docx,.pdf", "", async f => {
            btn.dataset.busy = "1";
            setHint("解析中…");
            try {
              const d = await extractFileText(f);
              append(d.text);
              setHint(d.note || `${f.name} · ${d.chars} 字`);
            } catch (e) {
              setHint(baseHint);
              toast(`${f.name}：${e.message}`);
            } finally {
              delete btn.dataset.busy;
            }
          });
        } else {
          pick("image/*", "environment", async f => {
            btn.dataset.busy = "1";
            setHint("识别中，约 5-20 秒…");
            try {
              const dataUrl = await compressImageFile(f);
              if (!dataUrl) throw new Error("图片读取失败，请换一张");
              const r = await fetch("/api/ocr", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ image: dataUrl, mode: ocrMode }),
              });
              if (!r.ok) {
                let msg = "识别失败";
                try { msg = (await r.json()).detail || msg; } catch {}
                throw new Error(msg);
              }
              const d = await r.json();
              append(d.text);
              setHint(`已识别 ${d.chars} 字，请核对后使用`);
            } catch (e) {
              setHint(baseHint);
              toast(e.message);
            } finally {
              delete btn.dataset.busy;
            }
          });
        }
      };
    });
  });
}

async function renderGrade(gid) {
  const [rub, hist, qs, set] = await Promise.all([
    api("/api/essay/rubrics"),
    api("/api/essay/history"),
    api("/api/essay/questions"),
    api("/api/settings"),
  ]);
  const hasKey = !!set.deepseek_api_key;  // 有 Key=AI 批改；无 Key=对照自评
  let history = hist.items;
  let curRef = "";  // 当前载入真题的参考答案（自评模式对照用）
  view.innerHTML = `
    <div class="page-head">
      <h2>${hasKey ? "AI 批改" : "对照自评"} · 申论 / 综应</h2>
      <p class="muted">${hasKey
        ? "按真实阅卷规则批改：要点逐条命中 + 四维评分 + 改写示范 · 可从真题库选题，也可自行粘贴"
        : "免 Key 模式：对照参考答案与评分细则自行评分，自评照常进统计"}</p>
      ${hasKey ? "" : `<div class="key-tip" id="gKeyTip">配置 DeepSeek Key 可解锁 AI 批改 →</div>`}
    </div>
    <div class="card">
      <select id="gZhenti" class="g-field">
        <option value="">从真题库选题（${qs.items.length} 道）…</option>
        ${qs.items.map(q => `<option value="${esc(q.id)}">[${esc(q.exam)}] ${esc(q.title)}（${q.total_score}分）</option>`).join("")}
      </select>
      <select id="gCat" class="g-field"></select>
      <label class="g-total">满分 <input id="gTotal" type="number" min="10" max="100" placeholder=""></label>
      <textarea id="gQ" rows="3" placeholder="【题目】粘贴题干，含作答要求与字数限制（必填）"></textarea>
      <div class="attach-bar" data-target="gQ" data-ocr="general" style="margin:4px 0 8px">
        <button type="button" class="attach-btn" data-mode="file">📎 导入</button>
        <button type="button" class="attach-btn" data-mode="image">📷 识别</button>
        <span class="attach-hint">导入题干</span>
      </div>
      <textarea id="gM" rows="5" placeholder="【给定材料】粘贴题目对应的材料（建议提供）"></textarea>
      <div class="attach-bar" data-target="gM" data-ocr="general" style="margin:4px 0 8px">
        <button type="button" class="attach-btn" data-mode="file">📎 导入</button>
        <button type="button" class="attach-btn" data-mode="image">📷 识别</button>
        <span class="attach-hint">材料较长建议用文件</span>
      </div>
      <textarea id="gA" rows="7" placeholder="【你的作答】粘贴你的答案（必填）；手写可拍照识别"></textarea>
      <div class="attach-bar" data-target="gA" data-ocr="essay" style="margin:4px 0 8px">
        <button type="button" class="attach-btn" data-mode="file">📎 导入</button>
        <button type="button" class="attach-btn" data-mode="image">📷 拍照识别</button>
        <span class="attach-hint">逐字转写，不纠错</span>
      </div>
      <div class="g-actions">
        <button class="btn btn-primary" id="gGo">${hasKey ? "开始批改" : "对照自评"}</button>
        <span id="gTip" class="muted"></span>
      </div>
    </div>
    <div id="gOut"></div>
    <div class="card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
        <h3 class="sec" style="margin:0">${UiIcon.html("chart", 15)}提分曲线</h3>
        <select id="gTrendCat" class="g-field" style="width:auto;margin:0;padding:5px 8px;font-size:calc(12.5px * var(--fs))">
          <option value="">全部题型</option>
          ${rub.items.map(r => `<option value="${r.key}">${esc(r.name)}</option>`).join("")}
        </select>
      </div>
      <div id="gTrend" class="gr-trend"></div>
    </div>
    <div class="card">
      <h3 class="sec">失分画像</h3>
      <div id="gProf"></div>
      <h3 class="sec" style="margin-top:14px">批改记录</h3>
      <div id="gHist"></div>
    </div>`;

  const gKeyTip = $("#gKeyTip");
  if (gKeyTip) gKeyTip.onclick = () => (location.hash = "#/settings");

  const catSel = $("#gCat"), totalIn = $("#gTotal");
  catSel.innerHTML = rub.items.map(
    r => `<option value="${r.key}">${esc(r.name)}（${esc(r.hint)}）</option>`).join("");
  const setDef = () => {
    const x = rub.items.find(x => x.key === catSel.value);
    totalIn.placeholder = x ? x.default_score : "";
  };
  catSel.onchange = setDef; setDef();
  bindAttachBars();

  $("#gZhenti").onchange = async e => {
    const qid = e.target.value;
    if (!qid) return;
    $("#gTip").textContent = "载入真题中…";
    const q = await api("/api/essay/question/" + qid);
    catSel.value = q.category; setDef();
    $("#gQ").value = q.question;
    $("#gM").value = q.material || "";
    totalIn.value = q.total_score || "";
    curRef = q.reference || "";
    $("#gTip").textContent = `已载入「${q.title}」`;
  };

  function drawProf() {
    const agg = {};
    history.forEach(it => {
      const a = agg[it.category] || (agg[it.category] = { n: 0, sum: 0, num: 0 });
      a.n++;
      if (it.total_score > 0 && it.score > 0) {
        a.sum += it.score / it.total_score; a.num++;
      }
    });
    const rows = Object.entries(agg).map(([k, a]) => {
      const pct = a.num ? Math.round(a.sum / a.num * 100) : null;
      const name = (rub.items.find(r => r.key === k) || {}).name || k;
      const color = pct === null ? "#999" : pct < 50 ? "#b3352b" : pct < 70 ? "#c77b1e" : "#4a7a4a";
      return `<div class="prof-row">
        <span class="prof-name">${esc(name)}</span>
        <span class="prof-bar"><span style="width:${pct === null ? 0 : pct}%;background:${color}"></span></span>
        <span class="prof-pct" style="color:${color}">${pct === null ? "待解析" : pct + "%"}</span>
        <span class="prof-n">${a.n}次</span>
      </div>`;
    });
    $("#gProf").innerHTML = rows.length
      ? rows.join('<div class="prof-tip muted">按题型平均得分率，靠前偏红 = 薄弱环节</div>')
      : '<p class="muted">暂无批改记录</p>';
  }

  function drawHist() {
    $("#gHist").innerHTML = history.length ? history.map(it => `
      <div class="gh-item" data-id="${it.id}">
        <span class="tag">${esc((rub.items.find(r => r.key === it.category) || {}).name || it.category)}</span>
        <b>${esc((it.summary || "").replace(/^#+\s*/, ""))}</b>
        <span class="muted gh-date">${new Date(it.created_at * 1000).toLocaleString("zh-CN")}</span>
      </div>`).join("")
      : '<p class="muted">暂无批改记录</p>';
    async function openGradeDetail(id) {
      const d = await api("/api/essay/history/" + id);
      let struct = null;
      try {
        const pts = JSON.parse(d.points_json || "[]");
        const dims = JSON.parse(d.dims_json || "[]");
        const rw = JSON.parse(d.rewrite_json || "{}");
        if (pts.length || dims.length) {
          const lines = (d.result || "").split("\n");
          struct = { score: d.score || 0, level: d.level || "",
            summary: (lines[1] || "").replace(/^（/, "").replace(/）$/, ""),
            points: pts, dims, problems: [], suggestions: [], rewrite: rw };
        }
      } catch (e) { /* 旧记录无结构化字段 */ }
      const inner = struct
        ? mGradeResultHtml(struct, d.total_score || 0)
        : `<div class="md-body">${md(d.result)}</div>`;
      const out = $("#gOut");
      if (!out) return;
      out.innerHTML = `
        <div class="card g-detail">
          <p class="muted">历史批改 · ${new Date(d.created_at * 1000).toLocaleString("zh-CN")}</p>
          ${inner}
        </div>`;
      window.scrollTo({ top: out.offsetTop - 10, behavior: "smooth" });
    }
    $$(".gh-item").forEach(el => el.onclick = () => openGradeDetail(el.dataset.id));
    return openGradeDetail;
  }
  async function drawTrend() {
    const sel = $("#gTrendCat");
    const cat = sel ? sel.value : "";
    try {
      const t = await api("/api/essay/trend?category=" + encodeURIComponent(cat) + "&limit=40");
      // 已离开批改页时 #gTrend 已不存在 —— 丢弃过期结果（同 #mstBody 的守卫）
      const box = $("#gTrend");
      if (box) box.innerHTML = mTrendSvg(t.items);
    } catch (e) {
      const box = $("#gTrend");
      if (box) box.innerHTML = "";
    }
  }
  $("#gTrendCat").onchange = drawTrend;
  drawProf();
  const openDetail = drawHist();
  drawTrend();
  if (gid) openDetail(gid).catch(() => {});

  /* ---- 免 Key 对照自评：参考答案 + 按 rubric 维度勾选评分 ---- */
  function runSelfGrade() {
    const question = $("#gQ").value.trim(), answer = $("#gA").value.trim();
    if (!question || !answer) { toast("题目与作答必填"); return; }
    const r0 = rub.items.find(x => x.key === catSel.value);
    const total = parseInt(totalIn.value) || (r0 ? r0.default_score : 0);
    const points = (r0 && r0.points && r0.points.length ? r0.points : null)
      || ["要点全面，覆盖题干要求", "条理清晰，分条作答", "表述准确、语言规范"];
    $("#gOut").innerHTML = `
      <div class="card self-grade">
        <h3>对照自评 · ${esc(r0 ? r0.name : "")}（满分 ${total} 分）</h3>
        ${curRef
          ? `<details class="sg-ref" open><summary>${UiIcon.html("book", 14)}参考答案（先自己打分再对照）</summary>
               <div class="md-body">${md(curRef)}</div></details>`
          : `<p class="muted">未载入真题参考答案，请按下方评分细则自评</p>`}
        <div class="cfg-label">评分细则逐项勾选（做到的打勾）</div>
        <div class="sg-checks">
          ${points.map((p, i) => `
            <label class="sg-check"><input type="checkbox" data-i="${i}"/>
              <span>${esc(p)}</span></label>`).join("")}
        </div>
        <div class="sg-score-row">
          <label>自评得分 <input type="number" id="sgScore" min="0" max="${total}"
            value="${Math.round(total * 0.6)}" style="width:72px"/> / ${total} 分</label>
        </div>
        <textarea id="sgNote" rows="2" placeholder="自评小结（可选）：哪里失分、怎么改"></textarea>
        <button class="btn btn-primary btn-block" id="sgSubmit">提交自评并存入记录</button>
        <span id="sgTip" class="muted"></span>
      </div>`;
    window.scrollTo({ top: $("#gOut").offsetTop - 10, behavior: "smooth" });

    $("#sgSubmit").onclick = async () => {
      const btn = $("#sgSubmit");
      btn.disabled = true;
      const checks = $$(".sg-check input", $("#gOut")).map(c => ({
        text: c.nextElementSibling.textContent, ok: c.checked }));
      try {
        const r = await api("/api/essay/self-grade", {
          category: catSel.value, question, answer,
          total_score: total, score: +$("#sgScore").value || 0,
          checks, note: $("#sgNote").value.trim(),
        });
        if (!r.ok) { toast(r.error || "自评提交失败"); btn.disabled = false; return; }
        $("#gOut").innerHTML = `
          <div class="card g-detail">
            <p class="muted">对照自评 · 已存入批改记录</p>
            <div class="md-body">${md(r.result)}</div>
          </div>`;
        history.unshift({
          id: r.id, category: catSel.value, question,
          total_score: r.total, score: r.score,
          summary: r.result.split("\n")[0].replace(/^#+\s*/, "").slice(0, 60),
          created_at: Date.now() / 1000,
        });
        drawProf(); drawHist();
        noteResult(r.score >= r.total * 0.6);
        toast("✅ 自评已存入记录");
      } catch (e) {
        toast("自评提交失败：" + e.message);
        btn.disabled = false;
      }
    };
  }

  let busy = false;
  $("#gGo").onclick = async () => {
    if (busy) return;
    if (!hasKey) { runSelfGrade(); return; }  // 免 Key：对照自评
    const question = $("#gQ").value.trim(), answer = $("#gA").value.trim();
    if (!question || !answer) { toast("题目与作答必填"); return; }
    busy = true; $("#gGo").disabled = true;
    $("#gTip").textContent = "批改中，约 30-60 秒…";
    $("#gOut").innerHTML = `<div class="card g-detail"><div class="md-body" id="gRes"></div></div>`;
    const box = $("#gRes");
    let full = "", lastData = null;
    try {
      const r = await fetch("/api/essay/grade", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          category: catSel.value, question, answer,
          material: $("#gM").value.trim(),
          reference: curRef,
          total_score: parseInt(totalIn.value) || 0,
        }),
      });
      if (!r.ok) throw new Error(await r.text());
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const frames = buf.split("\n\n");
        buf = frames.pop();
        for (const f of frames) {
          const line = f.split("\n").find(l => l.startsWith("data:"));
          if (!line) continue;
          const ev = JSON.parse(line.slice(5).trim());
          if (ev.type === "phase") { $("#gTip").textContent = ev.text; }
          else if (ev.type === "result") {
            lastData = ev.data;
            box.classList.remove("md-body");
            box.innerHTML = mGradeResultHtml(ev.data, ev.total, ev.reference_origin, ev.reference_exam);
          }
          else if (ev.type === "fallback") { full = ev.text; box.innerHTML = md(full); }
          else if (ev.type === "delta") { full += ev.text; box.innerHTML = md(full); }
          else if (ev.type === "error") { full += `\n\n⚠ ${ev.text}`; box.innerHTML = md(full); }
          else if (ev.type === "saved") {
            let score = 0, total = parseInt(totalIn.value) || 0;
            if (lastData) { score = Number(lastData.score || 0); total = lastData.total || total; }
            else { const m = full.match(/总分[：:]\s*(\d+(?:\.\d+)?)/); score = m ? +m[1] : 0; }
            history.unshift({
              id: +ev.text, category: catSel.value, question,
              total_score: total, score, level: lastData ? (lastData.level || "") : "",
              summary: lastData ? (lastData.summary || "").slice(0, 60) : full.split("\n")[0].slice(0, 60),
              created_at: Date.now() / 1000,
            });
            drawProf(); drawHist(); drawTrend();
          }
        }
      }
      $("#gTip").textContent = "批改完成，已存入记录";
    } catch (e) {
      box.innerHTML = md(full + `\n\n⚠ 请求失败：${esc(e.message)}`);
      $("#gTip").textContent = "批改失败，可重试";
    }
    busy = false; $("#gGo").disabled = false;
  };
}

/* ---------- AI 答疑（不做题也能问，SSE 流式） ---------- */

const AI_ASK_KEY = "goshor_ai_ask";

function aiAskLoad() {
  try { return JSON.parse(localStorage.getItem(AI_ASK_KEY)) || []; }
  catch (e) { return []; }
}
function aiAskSave(m) {
  try { localStorage.setItem(AI_ASK_KEY, JSON.stringify(m.slice(-100))); } catch (e) {}
}

async function renderAiAsk() {
  const chips = [
    "国考行测怎么分配时间", "申论大作文怎么立意", "行测和职测有什么区别",
    "资料分析常考陷阱有哪些", "数量关系做题慢怎么提速", "C类综应备考规划建议",
  ];
  let msgs = aiAskLoad();
  let streaming = false;
  // 停止生成：fetch 带 AbortSignal，点「停止」即断开 SSE；服务端据此关掉上游请求
  let abortCtl = null;
  let stopHandler = null;

  view.innerHTML = `
    <div class="card" style="display:flex;flex-direction:column;min-height:72vh">
      <div id="aiList" style="flex:1;overflow-y:auto;padding:4px 0"></div>
      <div id="aiChips" style="display:flex;flex-wrap:wrap;gap:6px;margin:8px 0 0">
        ${chips.map(c => `<button class="btn" data-q="${esc(c)}" style="font-size:calc(12px * var(--fs));padding:4px 10px">${esc(c)}</button>`).join("")}
      </div>
      <div id="aiPreviews" style="display:flex;flex-wrap:wrap;gap:6px;margin:6px 0 0"></div>
      <div style="display:flex;gap:8px;margin-top:8px;align-items:flex-end">
        <label id="aiCamBtn" style="cursor:pointer;display:flex;align-items:center;justify-content:center;width:34px;height:34px;border:1px solid var(--line,#ddd);border-radius:8px;flex-shrink:0" title="拍照搜题" aria-label="拍照搜题">
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/></svg>
          <input type="file" accept="image/*" capture="environment" style="display:none" id="aiCamera">
        </label>
        <label id="aiImgBtn" style="cursor:pointer;display:flex;align-items:center;justify-content:center;width:34px;height:34px;border:1px solid var(--line,#ddd);border-radius:8px;flex-shrink:0" title="相册或文件" aria-label="从相册或文件选择">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21.4 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>
          <input type="file" accept="image/*,.txt,.text,.md,.markdown,.csv,.json,.docx,.pdf" multiple style="display:none" id="aiFile">
        </label>
        <textarea id="aiInput" rows="2" placeholder="随便问：考点 · 技巧 · 规划…"
          style="flex:1;resize:none;border:1px solid var(--line,#ddd);border-radius:10px;padding:8px;font-size:calc(15px * var(--fs));font-family:inherit;background:transparent;color:inherit"></textarea>
        <button class="btn" id="aiGo" style="padding:8px 14px">发送</button>
      </div>
      <button class="btn btn-block" id="aiNew" style="margin-top:8px">${UiIcon.html("chat", 14)}新对话</button>
      <p style="text-align:center;color:var(--ink-2,#999);font-size:calc(12px * var(--fs));margin:8px 0 0">内容由 AI 生成，仅供参考</p>
    </div>`;

  // DOM 引用一次性捕获：流式回调只写闭包变量，中途切页不会触发 null 报错
  const list = $("#aiList");
  const input = $("#aiInput");
  const goBtn = $("#aiGo");
  const newBtn = $("#aiNew");
  const fileInput = $("#aiFile");
  const cameraInput = $("#aiCamera");
  const previewBox = $("#aiPreviews");
  let attachedImages = [];
  // 文件只留解析出的文本，不进 localStorage（几万字会撑爆配额）
  let attachedFiles = [];
  const ATTACH_TEXT_BUDGET = 8000;
  // 后端 app/ai.py 的 ASK_MAX_TEXT=4000 会静默截断超长消息，留余量给小标题
  const ASK_CHUNK = 3800;
  const ASK_MAX_MESSAGES = 12;   // 与后端 app/ai.py 一致

  const compressImage = (file) => new Promise(resolve => {
    const reader = new FileReader();
    reader.onerror = () => resolve("");
    reader.onload = e => {
      const img = new Image();
      img.onerror = () => resolve("");
      img.onload = () => {
        const maxW = 1024;
        let w = img.width, h = img.height;
        if (w > maxW) { h = h * maxW / w; w = maxW; }
        const canvas = document.createElement("canvas");
        canvas.width = w; canvas.height = h;
        canvas.getContext("2d").drawImage(img, 0, 0, w, h);
        resolve(canvas.toDataURL("image/jpeg", 0.8));
      };
      img.src = e.target.result;
    };
    reader.readAsDataURL(file);
  });

  const renderPreviews = () => {
    const imgs = attachedImages.map((src, i) =>
      `<div style="position:relative;width:56px;height:56px">
        <img src="${src}" style="width:100%;height:100%;object-fit:cover;border-radius:6px;border:1px solid var(--line,#ddd)">
        <span data-rm="img:${i}" style="position:absolute;top:-6px;right:-6px;width:18px;height:18px;background:var(--cinnabar,#a33);color:#fff;border-radius:50%;display:flex;align-items:center;justify-content:center;cursor:pointer;font-size:calc(12px * var(--fs));line-height:1">×</span>
      </div>`).join("");
    const docs = attachedFiles.map((f, i) =>
      `<span style="position:relative;display:inline-flex;align-items:center;gap:5px;max-width:230px;padding:5px 23px 5px 9px;border:1px solid var(--line,#ddd);border-radius:8px;font-size:calc(11.5px * var(--fs));color:var(--ink-2,#666)">
        <span aria-hidden="true">📄</span>
        <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(f.name)}</span>
        <span style="color:var(--ink-3,#999);flex:none">${f.chars} 字</span>
        <span data-rm="file:${i}" role="button" tabindex="0" aria-label="移除 ${esc(f.name)}" style="position:absolute;top:50%;right:5px;transform:translateY(-50%);cursor:pointer;color:var(--cinnabar,#a33)">×</span>
      </span>`).join("");
    previewBox.innerHTML = imgs + docs;
    previewBox.querySelectorAll("[data-rm]").forEach(el => {
      el.onclick = () => {
        const [kind, idx] = el.dataset.rm.split(":");
        (kind === "img" ? attachedImages : attachedFiles).splice(+idx, 1);
        renderPreviews();
      };
    });
  };

  const attachFiles = async (inputEl) => {
    // 图片压缩后走多模态；其余类型交给后端解成文本，与桌面上限一致
    for (const f of Array.from(inputEl.files || [])) {
      if (f.type.startsWith("image/")) {
        if (attachedImages.length >= 3) { toast("图片最多 3 张"); continue; }
        const compressed = await compressImage(f);
        if (compressed) attachedImages.push(compressed);
        else toast(`${f.name}：图片读取失败，请换一张或另存为 JPG 再试`);
        continue;
      }
      try {
        const d = await extractFileText(f);
        const used = attachedFiles.reduce((n, x) => n + x.chars, 0);
        const room = ATTACH_TEXT_BUDGET - used;
        if (room <= 0) {
          toast(`附件正文已满 ${ATTACH_TEXT_BUDGET} 字，${f.name} 未加入`);
          continue;
        }
        // 超额不整份退回，取剩余额度留下能用的部分（与桌面端同构）
        const text = d.text.slice(0, room);
        const cut = text.length < d.text.length;
        attachedFiles.push({ name: f.name, text, chars: text.length });
        if (cut) toast(`${f.name} 取前 ${text.length} 字（合计上限 ${ATTACH_TEXT_BUDGET} 字）`);
        else if (d.truncated) toast(`${f.name} 内容较长，已截断`);
      } catch (e) {
        toast(`${f.name}：${e.message}`);
      }
    }
    renderPreviews();
    inputEl.value = "";
  };

  // 拍照与相册分开：capture="environment" 让手机直接调后置摄像头，
  // 相册入口保留 multiple，方便一次补传多张截图。
  cameraInput.onchange = () => attachFiles(cameraInput);
  fileInput.onchange = () => attachFiles(fileInput);

  const bubble = (role, text, images) => {
    const row = document.createElement("div");
    row.style.cssText = "display:flex;margin:10px 0;justify-content:" +
      (role === "user" ? "flex-end" : "flex-start");
    const b = document.createElement("div");
    b.style.cssText = "max-width:84%;padding:9px 13px;border-radius:12px;font-size:calc(14.5px * var(--fs));line-height:1.75" +
      (role === "user"
        ? ";background:var(--cinnabar,#a33);color:#fff;border-bottom-right-radius:4px;white-space:pre-wrap"
        : ";background:rgba(0,0,0,.05);border-bottom-left-radius:4px");
    if (images && images.length) {
      const imgHtml = images.map(src => `<img src="${src}" style="max-width:150px;max-height:150px;border-radius:6px;margin-bottom:6px;display:block">`).join("");
      if (role === "user") b.innerHTML = imgHtml + esc(text);
      else b.innerHTML = imgHtml + md(text || "");
    } else {
      if (role === "user") b.textContent = text;
      else b.innerHTML = md(text || "");
    }
    row.appendChild(b);
    list.appendChild(row);
    list.scrollTop = list.scrollHeight;
    return b;
  };

  const drawAll = () => {
    list.innerHTML = msgs.length ? "" :
      `<div style="text-align:center;color:var(--ink-2,#999);padding:32px 16px;font-size:calc(13.5px * var(--fs))">
        有什么想问的？考点讲法、速算技巧、备考节奏……<br>不做题也能随便聊。</div>`;
    msgs.forEach(m => bubble(m.role, m.content));
  };
  drawAll();

  const send = async () => {
    const ask = input.value.trim();
    const imgs = attachedImages.slice();
    const files = attachedFiles.slice();
    if ((!ask && !imgs.length && !files.length) || streaming) return;
    streaming = true;
    abortCtl = new AbortController();
    stopHandler = () => { try { abortCtl.abort(); } catch (e) {} };
    // 发送键就地变「停止」：长思考时用户能随时掐断，不必等它自己结束
    goBtn.textContent = "停止";
    goBtn.disabled = false;
    goBtn.onclick = stopHandler;
    input.value = "";
    attachedImages = [];
    attachedFiles = [];
    renderPreviews();
    const fileLine = files.map(f => `📄 ${f.name}`).join("\n");
    bubble("user", [fileLine, ask].filter(Boolean).join("\n") || "(附件)", imgs);

    let his = msgs.map(m => ({ role: m.role, content: m.content }));
    // 附件正文只进本次请求，不进历史。后端单条消息只保留 ASK_MAX_TEXT(4000)
    // 字且静默截断，所以按 ASK_CHUNK 切块、各作一条 user 消息排在提问之前
    // （与桌面端同构；合成一条会把 8000 字预算砍掉一半）。
    for (const f of files) {
      const total = Math.max(1, Math.ceil(f.text.length / ASK_CHUNK));
      for (let i = 0; i < f.text.length; i += ASK_CHUNK) {
        const k = i / ASK_CHUNK + 1;
        const head = total > 1
          ? `【附件：${f.name}（第 ${k}/${total} 段）】\n`
          : `【附件：${f.name}】\n`;
        his.push({ role: "user", content: head + f.text.slice(i, i + ASK_CHUNK) });
      }
    }
    const sendText = ask;
    if (imgs.length) {
      const content = [];
      if (sendText) content.push({ type: "text", text: sendText });
      for (const src of imgs) content.push({ type: "image_url", image_url: { url: src } });
      his.push({ role: "user", content });
    } else {
      his.push({ role: "user", content: sendText || "(见上方附件)" });
    }
    // 与后端 ASK_MAX_MESSAGES 同为 12：先自己截，附件块就不会挤掉更早的历史
    his = his.slice(-ASK_MAX_MESSAGES);

    let full = "";
    let think = "";
    let evid = [];
    const b = bubble("ai", "");
    const evidHtml = () => evid.length
      ? evid.map(e => `<details style="margin:0 0 8px"><summary style="cursor:pointer;font-size:calc(12px * var(--fs));color:var(--ink-2,#999)">${esc(e.title)}</summary><pre style="white-space:pre-wrap;font-family:ui-monospace,monospace;font-size:calc(11px * var(--fs));line-height:1.6;color:var(--ink-2,#999);margin:6px 0 0">${esc(e.text)}</pre></details>`).join("")
      : "";
    const t0 = Date.now();
    const paintWait = () => {
      if (full) return;
      const sec = Math.round((Date.now() - t0) / 1000);
      b.innerHTML = `<div style="color:var(--ink-2,#999);font-size:calc(12.5px * var(--fs))">${UiIcon.html("clock", 13)}思考中… ${sec}s`
        + (think ? ` · 已思考 ${think.length} 字` : "") + `</div>`;
    };
    paintWait();
    const waitTimer = setInterval(paintWait, 1000);

    try {
      const r = await fetch("/api/ai/ask", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ messages: his }),
        signal: abortCtl.signal,
      });
      if (!r.ok) throw new Error(await r.text());
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const frames = buf.split("\n\n");
        buf = frames.pop();
        for (const f of frames) {
          const line = f.split("\n").find(l => l.startsWith("data:"));
          if (!line) continue;
          const ev = JSON.parse(line.slice(5).trim());
          // deepseek-flash 默认开思考模式：把思考进度透出来，否则长思考时
          // 界面只有一句「思考中…」，用户会以为卡死（这是本页之前最像"卡住"的地方）
          if (ev.type === "think") {
            think += ev.text;
          } else if (ev.type === "evidence") {
            evid.push({ title: ev.title || "本机证据（点开核对）", text: ev.text || "" });
          } else if (ev.type === "delta") {
            full += ev.text;
            b.innerHTML = evidHtml() + md(full);
          } else if (ev.type === "error") {
            full += `\n\n⚠ ${aiErrorHint(ev.text)}`;
            b.innerHTML = evidHtml() + md(full);
          }
        }
      }
    } catch (e) {
      if (e.name === "AbortError") {
        // 主动停止：保留已生成的部分，不再提示"去设置"（那是失败才给的指引）
        b.innerHTML = evidHtml() + md(full ? full + "\n\n（已停止生成）" : "（已停止生成）");
      } else {
        full += `\n\n⚠ ${aiErrorHint(e.message)}`;
        b.innerHTML = evidHtml() + md(full) +
          `<div style="margin-top:8px"><a class="btn btn-sm" href="#/settings">去设置检查 Key / 模型</a></div>`;
      }
    } finally {
      clearInterval(waitTimer);
      abortCtl = null;
      stopHandler = null;
      goBtn.textContent = "发送";
      goBtn.onclick = send;
      goBtn.disabled = false;
    }
    list.scrollTop = list.scrollHeight;
    const savedTag = [imgs.length ? "[图片]" : "", files.length ? `[附件 ${files.length} 个]` : ""]
      .filter(Boolean).join(" ");
    const savedContent = savedTag ? `${savedTag} ${ask}`.trim() : ask;
    msgs = [...msgs, { role: "user", content: savedContent }];
    if (full.trim()) msgs = [...msgs, { role: "assistant", content: full }];
    aiAskSave(msgs);
    streaming = false;
    goBtn.disabled = false;
  };

  goBtn.onclick = send;
  [...view.querySelectorAll("#aiChips button")].forEach(x => {
    x.onclick = () => { input.value = x.dataset.q; send(); };
  });
  newBtn.onclick = () => {
    if (streaming) { toast("正在回答中，稍候再开新对话"); return; }
    msgs = [];
    aiAskSave(msgs);
    drawAll();
  };
}

/* ---------- 使用指南（常驻入口：三步上手 + 重播新手引导） ---------- */

function renderHelp() {
  const done = Pref.get("onboard_done", false);
  view.innerHTML = `
    <div class="card">
      <h3>三步上手</h3>
      <ol class="help-steps">
        <li><b>选一局开始</b><p>首页点「今日推荐练习」，系统按掌握度组 15 题，弱项优先；也可以进「去刷题」按模块组卷。</p></li>
        <li><b>做完马上复盘</b><p>答错的题自动进错题本。到「复习巩固」做到期复习，连续答对几次后错题才算真正消灭。</p></li>
        <li><b>卡住就问 AI</b><p>没思路、看不懂解析，直接在「AI 答疑」提问，支持拍照上传题目；不配置 Key 也能正常刷题。</p></li>
      </ol>
    </div>
    <div class="card">
      <h3>新手引导</h3>
      <p class="muted" style="margin:0 0 12px">首次进入首页会自动播放分步引导，跟着高亮走一遍即可；之后可随时点下面的按钮重看。</p>
      <button class="btn btn-primary btn-block" id="guideReplay">${done ? "重新播放新手引导" : "播放新手引导"}</button>
    </div>
    <div class="card">
      <h3>常用入口</h3>
      <div class="home-links" style="margin:0">
        <a class="home-link" href="#/plan">学习计划</a>
        <a class="home-link" href="#/reports">学习报告</a>
        <a class="home-link" href="#/settings">设置与数据</a>
        <a class="home-link" href="#/all">全部功能</a>
      </div>
    </div>`;
  const btn = $("#guideReplay");
  if (btn) btn.onclick = () => {
    Pref.set("guide_replay", true);
    if ((location.hash || "#/home") === "#/home") maybeOnboard();
    else location.hash = "#/home";
  };
}

/* ---------- AI 多轮追问式讲题（功能 2.5 · 苏格拉底式） ---------- */

async function renderGuide(arg) {
  const docId = parseInt(arg, 10) || 0;
  if (!docId) { view.innerHTML = `<div class="empty">题目不存在</div>`; return; }
  let doc = null;
  try { doc = await api(`/api/doc/${docId}`); } catch (e) { /* 下面统一处理 */ }
  if (!doc) { view.innerHTML = `<div class="empty">题目不存在或已删除</div>`; return; }
  const d = doc.data || {};
  const st = { history: [], streaming: false, done: false };

  view.innerHTML = `
    <div class="card">
      <div class="guide-head">
        <span class="guide-round" id="gRound">第 1 / 6 轮</span>
        <span class="guide-hint">AI 不直接报答案，会一步步反问你</span>
      </div>
      <div class="muted" style="font-size:calc(12.5px * var(--fs));margin:4px 0 8px">${esc([doc.kaodian, doc.module].filter(Boolean).join(" · "))}</div>
      <details class="material" style="margin-bottom:10px">
        <summary>题目原文（可折叠）</summary>
        <div class="mat-body">${d.material || ""}<div class="stem" style="margin-top:8px">${normalizeStem(d.stem || "")}</div></div>
      </details>
      <div class="guide-log" id="gLog"></div>
      <div class="guide-input">
        <textarea id="gInput" rows="2" placeholder="说说你的思路或答案…"></textarea>
        <button class="btn btn-primary" id="gSend">回答</button>
      </div>
      <button class="btn btn-block" id="gReveal" style="margin-top:8px">直接看完整解析</button>
    </div>`;

  const log = $("#gLog");
  const push = (role, text) => {
    const el = document.createElement("div");
    el.className = `guide-msg ${role}`;
    el.innerHTML = role === "me" ? esc(text) : md(text || "");
    log.appendChild(el);
    log.scrollTop = log.scrollHeight;
    return el;
  };

  async function turn(answer) {
    if (st.streaming || st.done) return;
    st.streaming = true;
    $("#gSend").disabled = true;
    if (answer) push("me", answer);
    const bubble = push("ai", "…");
    let shown = "", raw = "", parsed = null;
    try {
      const r = await fetch("/api/ai/guide", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ doc_id: docId, answer, history: st.history }),
      });
      if (!r.ok) throw new Error(await r.text());
      const reader = r.body.getReader(), dec = new TextDecoder();
      let buf = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const frames = buf.split("\n\n");
        buf = frames.pop();
        for (const f of frames) {
          const line = f.split("\n").find(l => l.startsWith("data:"));
          if (!line) continue;
          const ev = JSON.parse(line.slice(5).trim());
          if (ev.type === "delta") {
            raw += ev.text;
            shown = raw.split("@@")[0];   // 流式阶段隐藏 @@PHASE 标记
            bubble.innerHTML = md(shown);
            log.scrollTop = log.scrollHeight;
          } else if (ev.type === "result") {
            parsed = ev.data;
          } else if (ev.type === "error") {
            bubble.innerHTML = md(shown + `\n\n⚠ ${ev.text}`);
          }
        }
      }
    } catch (e) {
      bubble.innerHTML = md(shown + `\n\n⚠ 请求失败：${esc(e.message)}`);
    }
    const reply = (parsed && parsed.reply) ? parsed.reply : (shown || "…");
    bubble.innerHTML = md(reply);
    if (parsed) {
      st.history.push({ role: "assistant", content: reply });
      const maxR = parsed.max_rounds || 6;
      const gr = $("#gRound");
      if (gr) gr.textContent = `第 ${Math.min(parsed.round || 1, maxR)} / ${maxR} 轮`;
      if (parsed.phase === "answer") {
        st.done = true;
        push("ai", "✅ 已给出解析。可点下方「直接看完整解析」查看题目官方解析。");
        const gi = $("#gInput"); if (gi) gi.disabled = true;
      }
    }
    st.streaming = false;
    const gs = $("#gSend"); if (gs) gs.disabled = st.done;
    const gi = $("#gInput");
    if (gi && !st.done) gi.focus();
    log.scrollTop = log.scrollHeight;
  }

  $("#gSend").onclick = () => {
    const v = $("#gInput").value.trim();
    if (!v || st.streaming || st.done) return;
    $("#gInput").value = "";
    turn(v);
  };
  $("#gReveal").onclick = () => {
    const el = document.createElement("div");
    el.className = "guide-msg ai";
    el.innerHTML = `<b>完整解析</b><div style="margin-top:6px">${
      d.official ? rawHtml(String(d.official).slice(0, 6000)) : "（暂无官方解析）"}</div>`;
    log.appendChild(el);
    log.scrollTop = log.scrollHeight;
  };

  turn("");
}

/* ---------- 综应考点 ---------- */

async function renderZyNotes() {
  view.innerHTML = `
    <div class="page-head">
      <h2>综应考点</h2>
      <p class="muted">事业单位C类《综合应用能力》知识体系 · 点标题展开，可搜索</p>
    </div>
    <div class="card"><input id="zyQ" type="search" placeholder="搜索知识点标题或正文…" style="width:100%"></div>
    <div id="zyBody"></div>`;

  let notes;
  try {
    const r = await api("/api/zy/notes");
    notes = r.data;
  } catch (e) {
    $("#zyBody").innerHTML = `
      <div class="card">
        <h3>知识库加载失败</h3>
        <p class="muted">${esc(String((e && e.message) || e))}</p>
        <button class="btn btn-primary" id="zyRetry">重试</button>
      </div>`;
    $("#zyRetry").onclick = () => renderZyNotes();
    return;
  }
  const groups = (notes && notes.groups) || [];

  const draw = kw => {
    const k = (kw || "").trim().toLowerCase();
    const shown = groups.map(g => ({
      ...g,
      points: g.points.filter(p =>
        !k || p.title.toLowerCase().includes(k) || (p.body || "").toLowerCase().includes(k)),
    })).filter(g => g.points.length);
    const el = $("#zyBody");
    el.innerHTML = shown.length ? shown.map(g => `
      <div class="card">
        <h3 class="sec"><span style="color:var(--cinnabar)">${esc(g.icon)}</span> ${esc(g.name)} · ${g.points.length} 点</h3>
        <p class="muted" style="margin:0 0 4px;font-size:calc(12.5px * var(--fs))">${esc(g.desc)}</p>
        ${g.points.map(p => `
          <div class="zy-item">
            <div class="zy-head" style="display:flex;justify-content:space-between;align-items:center;padding:10px 0;border-top:1px solid var(--line-soft);cursor:pointer">
              <b style="font-size:calc(14.5px * var(--fs));line-height:1.4">${esc(p.title)}</b><span class="muted" style="margin-left:8px">▾</span>
            </div>
            <div class="zy-body" hidden style="padding-bottom:12px">
              ${md(p.body)}
              ${p.tips && p.tips.length ? `
                <div style="margin-top:8px;padding:8px 10px;background:#fbf6ec;border-left:3px solid var(--cinnabar)">
                  <b style="font-size:calc(13px * var(--fs))">⚠ 易错提醒</b>
                  <ul class="md-list" style="margin:4px 0 0;font-size:calc(12.5px * var(--fs));color:var(--ink-2)">
                    ${p.tips.map(t => `<li>${esc(t)}</li>`).join("")}
                  </ul>
                </div>` : ""}
            </div>
          </div>`).join("")}
      </div>`).join("") : `<div class="card muted" style="text-align:center;padding:18px">没有匹配「${esc(kw)}」的知识点</div>`;
    [...el.querySelectorAll(".zy-head")].forEach(h => {
      h.onclick = () => {
        const item = h.closest(".zy-item");
        const b = item.querySelector(".zy-body");
        b.hidden = !b.hidden;
        h.querySelector("span").textContent = b.hidden ? "▾" : "▴";
      };
    });
  };

  $("#zyQ").oninput = e => draw(e.target.value);
  draw("");
}

/* ---------- O2 行测速查手册 ---------- */

/* ---------- 速查页共用交互（C-3 范例 / C-4 提示分型 / L-1—L-4 / S-1—S-5 / V-1） ---------- */

const NotesUX = (() => {
  // S-2 轻量同义词表：同组词互相命中。不做分词，只解决「搜一个说法搜不到」。
  const SYN = [
    ["比重", "占比", "构成比", "比例"],
    ["平均数", "均值", "平均值", "平均量"],
    ["增长率", "增速", "增幅"],
    ["增长量", "增量"],
    ["基期", "上期", "前期"],
    ["隔年增长", "间隔增长"],
    ["容斥", "两集合", "三集合"],
    ["牛吃草", "牛儿吃草"],
    ["空瓶换水", "空瓶换酒"],
    ["公文", "应用文", "文书"],
    ["请示", "报批"],
    ["函", "公函"],
    ["纪要", "会议记录"],
    ["调研报告", "调查报告"],
    ["倡议书", "公开信"],
    ["工作方案", "实施方案"],
    ["归纳概括", "概括题"],
    ["综合分析", "分析题", "词句理解"],
    ["提出对策", "对策题", "解决问题"],
    ["贯彻执行", "公文写作", "应用文写作"],
    ["文章写作", "大作文", "申发论述"],
    ["分论点", "论证段"],
    ["行文脉络", "文章结构"],
    ["图形推理", "图推"],
    ["逻辑判断", "逻判"],
    ["资料分析", "资分"],
    ["言语理解", "言语"],
  ];

  const lower = s => String(s == null ? "" : s).toLowerCase();

  // 检索词集合：原词 + 同组词；长词优先，避免「增长」先吃掉「增长率」
  const synOf = raw => {
    const k = lower(raw).trim();
    if (!k) return [];
    const out = new Set([k]);
    if (k.length >= 2) {
      SYN.forEach(row => {
        if (row.some(w => lower(w).includes(k) || k.includes(lower(w)))) row.forEach(w => out.add(lower(w)));
      });
    }
    return [...out].filter(Boolean).sort((a, b) => b.length - a.length);
  };

  const countIn = (text, terms) => {
    if (!text || !terms.length) return 0;
    const s = lower(text);
    let n = 0;
    terms.forEach(t => {
      let i = s.indexOf(t);
      while (i >= 0) { n++; i = s.indexOf(t, i + t.length); }
    });
    return n;
  };

  // 考点命中权重：标题 > 提示 > 范例 > 正文（结果里标题命中排前面）
  const countPoint = (p, terms) => {
    if (!terms.length) return 0;
    let n = countIn(p.title, terms) * 4 + countIn(p.body, terms);
    (p.tips || []).forEach(t => { n += countIn(t, terms) * 2; });
    (p.examples || []).forEach(ex => {
      n += countIn(ex.q, terms);
      (ex.points || []).forEach(x => { n += countIn(x, terms); });
    });
    return n;
  };
  const inPoint = (p, terms) => countPoint(p, terms) > 0;

  // —— 高亮：markEsc 吃未转义文本，markHtml 吃 md() 已转义的 HTML ——
  const escHtml = s => String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const reOf = terms => terms.length
    ? new RegExp("(" + terms.map(t => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|") + ")", "gi")
    : null;
  const markEsc = (text, terms) => {
    const e = escHtml(text);
    const re = reOf(terms);
    return re ? e.replace(re, m => `<mark class="nx-hit">${m}</mark>`) : e;
  };
  const markHtml = (html, terms) => {
    const re = reOf(terms);
    if (!re || !html) return html;
    // 按标签切段，只替换文本段，避免把高亮插进属性里
    return String(html).split(/(<[^>]+>)/)
      .map(seg => seg.charAt(0) === "<" ? seg : seg.replace(re, m => `<mark class="nx-hit">${m}</mark>`))
      .join("");
  };

  // —— L-1 掌握度（本机偏好，不上传） ——
  const MK = "note_mastery";
  const mAll = () => {
    const v = Pref.get(MK, {});
    return v && typeof v === "object" ? v : {};
  };
  const mKey = (kind, gk, title) => `${kind}|${gk}|${title}`;
  const mDone = (kind, gk, title) => !!mAll()[mKey(kind, gk, title)];
  const mSet = (kind, gk, title, on) => {
    const m = mAll();
    const k = mKey(kind, gk, title);
    if (on) m[k] = 1; else delete m[k];
    Pref.set(MK, m);
    return !!on;
  };
  const mToggle = (kind, gk, title) => mSet(kind, gk, title, !mDone(kind, gk, title));
  const mProg = (kind, groups) => {
    const m = mAll();
    let done = 0, total = 0;
    (groups || []).forEach(g => (g.points || []).forEach(p => {
      total++;
      if (m[mKey(kind, g.key, p.title)]) done++;
    }));
    return { done, total };
  };

  // —— S-5 状态记忆：最近模块 / 展开的分类 / 两个筛选开关 ——
  const UK = "note_ui";
  const uiAll = () => {
    const v = Pref.get(UK, {});
    return v && typeof v === "object" ? v : {};
  };
  const uiGet = kind => Object.assign({ group: "", todo: false, hot: false, secs: {} }, uiAll()[kind] || {});
  const uiSet = (kind, patch) => {
    const u = uiAll();
    u[kind] = Object.assign(uiGet(kind), patch);
    Pref.set(UK, u);
  };

  // —— L-3 薄弱点回流（无数据时静默） ——
  let weakCache = null;
  const weakLoad = async () => {
    if (weakCache) return weakCache;
    try {
      const r = await api("/api/notes/weak");
      weakCache = (r && r.data) || { xc: {}, sl: {} };
    } catch (e) {
      weakCache = { xc: {}, sl: {} };
    }
    return weakCache;
  };
  const weakOf = (w, kind, gk, title) => {
    const g = (w && w[kind]) || {};
    const row = g[gk] || {};
    return Number(row[title] || 0);
  };

  // —— L-2 速查内自测：只记本机，不写 answers 表（那里按 doc_id 记账） ——
  const QK = "xc_quiz";
  const qAll = () => {
    const v = Pref.get(QK, {});
    return v && typeof v === "object" ? v : {};
  };
  const qGet = (gk, title, qi) => qAll()[`${gk}|${title}|${qi}`] || "";
  const qSet = (gk, title, qi, letter) => {
    const m = qAll();
    m[`${gk}|${title}|${qi}`] = letter;
    Pref.set(QK, m);
  };

  // —— L-4 跨页互链：行测 → 题库筛选（模块 + 关键词），由检索页消费 NOTE_DRILL ——
  const XC_MODULE = { ziliao: "资料分析", shuliang: "数量关系", panduan: "判断推理", yanyu: "言语理解", changshi: "常识判断" };
  const drillXc = (gk, title) => {
    const q = String(title).split("：")[0].split(":")[0].trim();
    NOTE_DRILL = { q, module: XC_MODULE[gk] || "", daclass: "", region: "", year: "", page: 1 };
    location.hash = "#/search";
  };

  // —— S-5 回到顶部：按钮随页面一起销毁，滚动监听自解绑 ——
  const topBtnHtml = `<button type="button" class="nx-top" id="nxTop" aria-label="回到页面顶部">↑ 顶部</button>`;
  const bindTop = () => {
    const btn = document.getElementById("nxTop");
    if (!btn) return;
    // 桌面端真正滚动的是 .view（overflow-y:auto），window 永远不滚。
    // 注意：绑定时正文可能还没渲染完，那时量出的 scrollHeight 不可信，
    // 所以容器**延迟到第一次滚动时再找**，并用捕获阶段监听所有滚动容器。
    const findBox = () => {
      let sc = btn.parentElement;
      while (sc && sc !== document.body && sc !== document.documentElement) {
        const oy = getComputedStyle(sc).overflowY;
        if ((oy === "auto" || oy === "scroll") && sc.scrollHeight > sc.clientHeight + 20) return sc;
        sc = sc.parentElement;
      }
      return null;
    };
    let box = null;
    const onScroll = () => {
      if (!document.body.contains(btn)) {
        document.removeEventListener("scroll", onScroll, true);
        window.removeEventListener("scroll", onScroll);
        return;
      }
      if (!box || !document.body.contains(box)) box = findBox();
      const pos = box ? box.scrollTop : (window.scrollY || 0);
      const viewH = box ? box.clientHeight : window.innerHeight;
      const max = box ? box.scrollHeight - box.clientHeight
        : Math.max(0, document.documentElement.scrollHeight - viewH);
      // 阈值随可滚动范围走：短页面只滚得动 200px 时，固定 420 会让按钮永不出现
      const thr = Math.min(400, Math.max(80, Math.round(max * 0.3)));
      btn.classList.toggle("on", pos > thr);
    };
    document.addEventListener("scroll", onScroll, { passive: true, capture: true });
    window.addEventListener("scroll", onScroll, { passive: true });
    btn.onclick = () => {
      const b = box || findBox();
      if (b) b.scrollTo({ top: 0, behavior: "smooth" });
      else window.scrollTo({ top: 0, behavior: "smooth" });
    };
    onScroll();
  };

  // —— S-3 首个命中定位 + pulse 一次 ——
  const pulseFirst = () => {
    const el = document.querySelector("[data-nx-hit='1']");
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("nx-pulse");
    setTimeout(() => el.classList.remove("nx-pulse"), 1500);
  };

  // —— S-4 无障碍：点击型 div 补 Enter / Space ——
  const bindKeys = root => {
    root.querySelectorAll("[role='button']").forEach(el => {
      el.onkeydown = e => {
        if (e.key === "Enter" || e.key === " " || e.key === "Spacebar") {
          e.preventDefault();
          el.click();
        }
      };
    });
  };

  return {
    SYN, synOf, countIn, countPoint, inPoint, markEsc, markHtml, escHtml,
    mDone, mSet, mToggle, mProg,
    uiGet, uiSet,
    weakLoad, weakOf,
    qGet, qSet,
    drillXc, topBtnHtml, bindTop, pulseFirst, bindKeys,
  };
})();

async function renderXcNotes() {
  const st = NotesUX.uiGet("xc");
  view.innerHTML = `
    <div class="page-head">
      <h2>行测速查</h2>
      <p class="muted">行测六个模块 · 点按钮跳到对应模块，模块内按分类分层</p>
    </div>
    <div class="card">
      <label class="nx-label" for="xcQ">搜索行测考点</label>
      <input id="xcQ" type="search" aria-label="搜索行测考点：标题、正文、易错提示"
        placeholder="搜索考点标题、公式、正文或提示…" style="width:100%">
      <div class="nx-flt-row">
        <span class="nx-meta" id="xcMeta" aria-live="polite"></span>
        <button type="button" class="btn btn-ghost nx-flt" id="xcTodo" aria-pressed="false">只看未掌握</button>
        <button type="button" class="btn btn-ghost nx-flt" id="xcHot" aria-pressed="false">只看高频</button>
      </div>
    </div>
    <div class="card" id="xcToc" style="padding:10px 12px"></div>
    <div id="xcBody"></div>
    ${NotesUX.topBtnHtml}`;

  const body = $("#xcBody");
  const toc = $("#xcToc");
  const meta = $("#xcMeta");

  let data, weak;
  try {
    const [r, w] = await Promise.all([api("/api/xc/notes"), NotesUX.weakLoad()]);
    data = r.data;
    weak = w;
  } catch (e) {
    body.innerHTML = `
      <div class="card">
        <h3>速查手册加载失败</h3>
        <p class="muted">${esc(String((e && e.message) || e))}</p>
        <button class="btn btn-primary" id="xcRetry">重试</button>
      </div>`;
    toc.innerHTML = "";
    $("#xcRetry").onclick = () => renderXcNotes();
    return;
  }
  const groups = (data && data.groups) || [];
  // N10：模块专属线图标（墨线勾形 + 朱砂点睛）；未知 key 回退到原单字
  const MI = (g, s) => ModuleIcon.html(g.key, s)
    || `<b style="color:var(--cinnabar);font-weight:600">${esc(g.icon)}</b>`;

  // 分层：小模块内部按「分类」聚合考点；没有登记分类的小模块保持平铺。
  const sectionsOf = g => {
    if (!g.sections || !g.sections.length) return [{ key: "", name: "", desc: "", points: g.points }];
    const map = new Map(g.sections.map(s => [s.key, { ...s, points: [] }]));
    g.points.forEach(p => {
      const s = map.get(p.section);
      if (s) s.points.push(p);
    });
    return [...map.values()].filter(s => s.points.length);
  };

  // S-5 记忆：当前模块 / 两个筛选 / 已展开的分类
  let xcSel = groups.some(g => g.key === st.group) ? st.group : "";
  let onlyTodo = !!st.todo;
  let onlyHot = !!st.hot;
  let SECS = Object.assign({}, st.secs || {});
  let terms = [];
  let hitMap = {};

  // C-4 提示分型：三桶渲染，旧数据（无 tip_kinds）全部按易错
  const TIP_KINDS = [["易错", "⚠ 易错点"], ["采分", "◎ 采分点"], ["时间", "⏱ 时间提醒"]];
  const tipsHtml = p => {
    if (!p.tips || !p.tips.length) return "";
    const kinds = p.tip_kinds || [];
    const buckets = { 易错: [], 采分: [], 时间: [] };
    p.tips.forEach((t, i) => {
      const kd = buckets[kinds[i]] ? kinds[i] : "易错";
      buckets[kd].push(t);
    });
    return TIP_KINDS.filter(([kd]) => buckets[kd].length).map(([kd, label]) => `
      <div class="nx-tips nx-tips-${kd}">
        <b>${label}</b>
        <ul class="md-list">${buckets[kd].map(t => `<li>${NotesUX.markEsc(t, terms)}</li>`).join("")}</ul>
      </div>`).join("");
  };

  // L-2 自测：选项可点，选完即判；作答只入本机偏好
  const quizBlock = (g, p, qs) => {
    if (!qs || !qs.length) return "";
    return qs.map((q, qi) => {
      const picked = NotesUX.qGet(g.key, p.title, qi);
      const opts = (q.options || []).map((o, i) => {
        const L = "ABCD"[i];
        const cls = !picked ? "" : (L === q.answer ? " ok" : (L === picked ? " bad" : ""));
        return `<button type="button" class="nx-opt${cls}" data-l="${L}"${picked ? " disabled" : ""}>
          <b>${L}</b><span>${NotesUX.markEsc(o, terms)}</span></button>`;
      }).join("");
      const verdict = !picked ? ""
        : picked === q.answer ? `<div class="nx-verdict ok">✓ 选 ${esc(picked)}，答对</div>`
          : `<div class="nx-verdict bad">✗ 选 ${esc(picked)}，正确答案 ${esc(q.answer)}</div>`;
      return `
      <div class="xc-quiz nx-quiz" data-qi="${qi}" data-a="${esc(q.answer)}">
        ${qs.length > 1 ? `<div class="nx-quiz-idx">题目 ${qi + 1} / ${qs.length}</div>` : ""}
        <div class="nx-quiz-q">${NotesUX.markEsc(q.q, terms)}</div>
        <div class="nx-opts">${opts}</div>
        ${picked ? "" : `<button type="button" class="btn btn-ghost xc-quiz-btn">查看答案与解析</button>`}
        <div class="xc-quiz-ans"${picked ? "" : " hidden"}>
          ${verdict}
          <b>答案：${esc(q.answer)}</b>
          <div class="nx-quiz-exp">${NotesUX.markEsc(q.explain, terms)}</div>
        </div>
      </div>`;
    }).join("");
  };

  // C-3 真题范例：默认折叠，避免把考点卡撑长
  const examplesHtml = p => {
    const exs = p.examples || [];
    if (!exs.length) return "";
    return `
      <div class="nx-ex">
        <button type="button" class="nx-ex-btn" aria-expanded="false">${UiIcon.html("paper", 13)}真题范例 ${exs.length} 例（点开看要点）</button>
        <div class="nx-ex-body" hidden>
          ${exs.map(ex => `
            <div class="nx-ex-item">
              <div class="nx-ex-q">${NotesUX.markEsc(ex.q, terms)}</div>
              <ul class="md-list">${(ex.points || []).map(x => `<li>${NotesUX.markEsc(x, terms)}</li>`).join("")}</ul>
            </div>`).join("")}
          ${data.example_note ? `<p class="nx-ex-note">${esc(data.example_note)}</p>` : ""}
        </div>
      </div>`;
  };

  const pointHtml = (g, p) => {
    const done = NotesUX.mDone("xc", g.key, p.title);
    const wk = NotesUX.weakOf(weak, "xc", g.key, p.title);
    const hits = hitMap[`${g.key}|${p.title}`] || 0;
    // 既有契约：题库渲染统一走 quizzesHtml(p.quizzes)，考点与模块由闭包带入
    const quizzesHtml = qs => quizBlock(g, p, qs);
    return `
      <div class="zy-item nx-point" data-g="${esc(g.key)}" data-t="${esc(p.title)}"${hits ? ` data-nx-hit="1"` : ""}>
        <div class="zy-head">
          <button type="button" class="nx-title" aria-expanded="false">
            <b>${NotesUX.markEsc(p.title, terms)}</b>
            ${p.hot ? `<span class="nx-hot" title="按近五年真题篇数筛出的高频考点">★ 高频</span>` : ""}
            ${wk ? `<span class="nx-weak" title="错题本里映射到本考点的错题数">错 ${wk > 999 ? "999+" : wk} 次</span>` : ""}
            <span class="nx-arrow" aria-hidden="true">▾</span>
          </button>
          <button type="button" class="nx-master${done ? " on" : ""}" aria-pressed="${done ? "true" : "false"}"
            title="标记掌握度（只存本机）">${done ? "✓ 已掌握" : "待复习"}</button>
        </div>
        <div class="zy-body" hidden>
          ${md(p.body)}
          ${tipsHtml(p)}
          ${examplesHtml(p)}
          ${quizzesHtml(p.quizzes)}
          <div class="nx-foot">
            <button type="button" class="btn btn-ghost nx-drill" data-g="${esc(g.key)}" data-t="${esc(p.title)}"
              >去练同类题 →</button>
            <span class="nx-foot-hint">在题库按「${esc(p.title.split("：")[0])}」筛选</span>
          </div>
        </div>
      </div>`;
  };

  // 目录：六个大框按钮（两列三行），点一次进入该模块，再点一次返回入口页
  const TOC_BTN = "display:flex;flex-direction:column;gap:4px;text-align:left;padding:12px 13px;border:1px solid var(--line);"
    + "border-radius:14px;background:rgba(178,58,48,.02);cursor:pointer;min-height:104px;position:relative;width:100%";
  const TOC_ON = TOC_BTN + ";border-color:var(--cinnabar);background:rgba(178,58,48,.07)";
  const drawToc = counts => {
    if (!groups.length) { toc.innerHTML = ""; return; }
    const pr = NotesUX.mProg("xc", groups);
    const total = groups.reduce((s, g) => s + (counts[g.key] === undefined ? g.points.length : counts[g.key]), 0);
    toc.innerHTML = `
      <div class="nx-toc-head">
        <b>六个模块</b>
        <span class="nx-toc-desc">点大框进入该模块，再点一次返回入口页 · 本页 ${total} 个考点</span>
        <span class="nx-prog" aria-label="掌握进度">已掌握 <b id="xcProgDone">${pr.done}</b> / ${pr.total}</span>
      </div>
      <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px">
        ${groups.map((g, gi) => {
          const n = counts[g.key] === undefined ? g.points.length : counts[g.key];
          const on = g.key === xcSel;
          const gp = NotesUX.mProg("xc", [g]);
          return `<button type="button" class="xc-toc" data-g="${esc(g.key)}" aria-pressed="${on ? "true" : "false"}"
            style="${on ? TOC_ON : TOC_BTN}">
            <span class="nx-no" aria-hidden="true" style="position:absolute;top:8px;right:10px">${String(gi + 1).padStart(2, "0")}</span>
            <span style="font-size:calc(14px * var(--fs));font-weight:600;color:${on ? "var(--cinnabar)" : "var(--ink)"};display:flex;align-items:center;gap:5px;padding-right:18px">
              ${MI(g, 22)}${esc(g.name)}
              <span class="muted" style="font-size:calc(11.5px * var(--fs));font-weight:400">${n}</span>
            </span>
            <span class="muted" style="font-size:calc(11.5px * var(--fs));line-height:1.55">${esc(g.desc)}</span>
            <span class="nx-toc-prog">掌握 ${gp.done}/${gp.total}</span></button>`;
        }).join("")}
      </div>`;
    $$(".xc-toc", toc).forEach(a => {
      a.onclick = () => {
        const key = a.dataset.g;
        if (key === xcSel && !$("#xcQ").value.trim()) xcSel = "";
        else { xcSel = key; $("#xcQ").value = ""; }
        NotesUX.uiSet("xc", { group: xcSel });
        draw("");
        body.scrollIntoView({ behavior: "smooth", block: "start" });
      };
    });
  };

  const syncProg = () => {
    const pr = NotesUX.mProg("xc", groups);
    const el = $("#xcProgDone");
    if (el) el.textContent = pr.done;
    $$(".xc-toc", toc).forEach(a => {
      const g = groups.find(x => x.key === a.dataset.g);
      const s = a.querySelector(".nx-toc-prog");
      if (g && s) { const gp = NotesUX.mProg("xc", [g]); s.textContent = `掌握 ${gp.done} / ${gp.total}`; }
    });
  };

  const draw = kw => {
    const k = (kw || "").trim().toLowerCase();
    terms = NotesUX.synOf(k);
    hitMap = {};
    const matchPoint = p => {
      if (!k) return true;
      if (p.title.toLowerCase().includes(k)) return true;
      if ((p.body || "").toLowerCase().includes(k)) return true;
      if ((p.tips || []).some(t => String(t).toLowerCase().includes(k))) return true;
      return NotesUX.inPoint(p, terms);
    };
    const shown = groups.map(g => ({
      ...g,
      points: g.points.filter(p => {
        if (onlyTodo && NotesUX.mDone("xc", g.key, p.title)) return false;
        if (onlyHot && !p.hot) return false;
        return matchPoint(p);
      }),
    })).filter(g => g.points.length);
    groups.forEach(g => g.points.forEach(p => {
      const n = NotesUX.countPoint(p, terms);
      if (n) hitMap[`${g.key}|${p.title}`] = n;
    }));
    const counts = {};
    groups.forEach(g => {
      const m = shown.find(s => s.key === g.key);
      counts[g.key] = m ? m.points.length : 0;
    });
    drawToc(counts);
    const hitN = shown.reduce((s, g) => s + g.points.length, 0);
    const pr = NotesUX.mProg("xc", groups);
    if (k) meta.textContent = `命中 ${hitN} 个考点${onlyTodo || onlyHot ? "（已叠加筛选）" : ""}`;
    else meta.textContent = `共 ${groups.reduce((s, g) => s + g.points.length, 0)} 个考点 · 掌握 ${pr.done}/${pr.total}`;
    $("#xcTodo").setAttribute("aria-pressed", onlyTodo ? "true" : "false");
    $("#xcHot").setAttribute("aria-pressed", onlyHot ? "true" : "false");
    $("#xcTodo").classList.toggle("on", onlyTodo);
    $("#xcHot").classList.toggle("on", onlyHot);
    const el = body;
    if (!shown.length) {
      el.innerHTML = `<div class="card muted" style="text-align:center;padding:18px">没有匹配「${esc(kw)}」的考点${
        onlyTodo || onlyHot ? "（可先关掉筛选）" : ""}</div>`;
      return;
    }
    if (!k && !xcSel) {
      const total = groups.reduce((s, g) => s + g.points.length, 0);
      const hotN = groups.reduce((s, g) => s + g.points.filter(p => p.hot).length, 0);
      el.innerHTML = `<div class="card">
        <h3 class="sec">行测速查 · 六个模块</h3>
        <p class="muted" style="margin:0 0 6px;font-size:calc(12.5px * var(--fs))">
          共 ${groups.length} 个模块、${total} 个考点。点上方大框进入对应模块；再点一次同一模块可回到本页。</p>
        <div class="nx-entry-bar">
          <span>掌握度 <b>${pr.done}</b> / ${pr.total}</span>
          <span class="nx-bar"><i style="width:${pr.total ? Math.round(pr.done / pr.total * 100) : 0}%"></i></span>
          <span class="muted">★ 高频 ${hotN} 个</span>
        </div>
        ${groups.map(g => `<div style="padding:8px 0;border-top:1px solid var(--line-soft)">
          <div style="display:flex;align-items:center;gap:8px;font-size:calc(13px * var(--fs))">
            ${MI(g, 20)}<b>${esc(g.name)}</b>
            <span class="muted" style="margin-left:auto;white-space:nowrap;font-size:calc(11.5px * var(--fs))">${(g.sections || []).length} 分类 · ${g.points.length} 考点</span>
          </div>
          <div class="muted" style="font-size:calc(11.5px * var(--fs));margin-top:2px">${esc(g.desc)}</div>
        </div>`).join("")}
      </div>`;
      return;
    }
    // 筛选只作用在 shown 上；选中模块被筛空时留在模块内，给可回退的空态
    const sel = k ? null : shown.find(g => g.key === xcSel);
    if (!k && !sel) {
      el.innerHTML = `<div class="card muted" style="text-align:center;padding:18px">
        「${esc((groups.find(g => g.key === xcSel) || {}).name || "")}」在当前筛选下没有考点
        <button type="button" class="btn btn-ghost xc-back" style="margin-left:8px">← 返回六个模块</button></div>`;
      const back = el.querySelector(".xc-back");
      if (back) back.onclick = () => { xcSel = ""; NotesUX.uiSet("xc", { group: "" }); draw(""); };
      return;
    }
    const list = k ? shown : [sel];
    const prefix = k ? "" : `<div style="margin:0 0 8px"><button class="btn btn-ghost xc-back" style="font-size:calc(12px * var(--fs));padding:4px 12px">← 返回六个模块</button></div>`;
    el.innerHTML = prefix + list.map(g => {
      const secs = sectionsOf(g);
      return `
      <div class="card" id="xc-${esc(g.key)}">
        <h3 class="sec">${MI(g, 22)} ${esc(g.name)} · ${g.points.length} 点
          <button class="btn btn-ghost xc-toggle" style="float:right;font-size:calc(12px * var(--fs));padding:1px 9px">展开全部</button></h3>
        <p class="muted" style="margin:0 0 4px;font-size:calc(12.5px * var(--fs))">${esc(g.desc)}</p>
        ${secs.map(s => {
          const open = !!SECS[`${g.key}|${s.key}`];
          const sd = s.points.filter(p => NotesUX.mDone("xc", g.key, p.title)).length;
          return `
          <div class="xc-sec" id="xc-${esc(g.key)}-${esc(s.key)}">
            ${s.name ? `
            <div class="xc-sec-head" role="button" tabindex="0" aria-expanded="${k || open ? "true" : "false"}" style="display:flex;align-items:center;gap:8px;margin:10px 0 0;padding:6px 9px;background:rgba(178,58,48,.05);border-left:3px solid var(--cinnabar);cursor:pointer">
              <b style="font-size:calc(13px * var(--fs))">${esc(s.name)}</b>
              <span class="muted" style="font-size:calc(11.5px * var(--fs))">${s.points.length} 点</span>
              <span class="nx-sec-prog">掌握 ${sd}/${s.points.length}</span>
              <span class="xc-sec-arrow muted" style="margin-left:auto">${k ? "▴" : "▾"}</span>
            </div>
            <p class="xc-sec-desc muted"${k ? "" : " hidden"} style="margin:0;padding:2px 2px 2px 9px;font-size:calc(11.5px * var(--fs))">${esc(s.desc)}</p>` : ""}
            <div class="xc-sec-body"${k ? "" : " hidden"}>
              ${s.points.map(p => pointHtml(g, p)).join("")}
            </div>
          </div>`;
        }).join("")}
      </div>`;
    }).join("");
    const back = el.querySelector(".xc-back");
    if (back) back.onclick = () => {
      xcSel = "";
      NotesUX.uiSet("xc", { group: "" });
      draw("");
      body.scrollIntoView({ behavior: "smooth", block: "start" });
    };
    // S-5 恢复上次展开的分类（默认收起契约不变，只是渲染后补开）
    Object.keys(SECS).forEach(kk => {
      if (!SECS[kk]) return;
      const sec = document.getElementById(`xc-${kk.replace("|", "-")}`);
      if (!sec) return;
      const b = sec.querySelector(".xc-sec-body");
      if (!b) return;
      b.hidden = false;
      const desc = sec.querySelector(".xc-sec-desc");
      if (desc) desc.hidden = false;
      const ar = sec.querySelector(".xc-sec-arrow");
      if (ar) ar.textContent = "▴";
      const h = sec.querySelector(".xc-sec-head");
      if (h) h.setAttribute("aria-expanded", "true");
    });
    $$(".xc-sec-head", el).forEach(h => {
      h.onclick = () => {
        const sec = h.closest(".xc-sec");
        const b = sec.querySelector(".xc-sec-body");
        const desc = sec.querySelector(".xc-sec-desc");
        b.hidden = !b.hidden;
        if (desc) desc.hidden = b.hidden;
        const ar = h.querySelector(".xc-sec-arrow");
        if (ar) ar.textContent = b.hidden ? "▾" : "▴";
        h.setAttribute("aria-expanded", b.hidden ? "false" : "true");
        const gk = ((sec.closest(".card") || {}).id || "").replace(/^xc-/, "");
        const sk = (sec.id || "").replace(`xc-${gk}-`, "");
        const kk = `${gk}|${sk}`;
        if (b.hidden) delete SECS[kk]; else SECS[kk] = 1;
        NotesUX.uiSet("xc", { secs: SECS });
      };
    });
    $$(".nx-title", el).forEach(btn => {
      btn.onclick = () => {
        const item = btn.closest(".zy-item");
        const b = item.querySelector(".zy-body");
        b.hidden = !b.hidden;
        btn.setAttribute("aria-expanded", b.hidden ? "false" : "true");
        const ar = btn.querySelector(".nx-arrow");
        if (ar) ar.textContent = b.hidden ? "▾" : "▴";
      };
    });
    $$(".nx-master", el).forEach(btn => {
      btn.onclick = e => {
        e.stopPropagation();
        const item = btn.closest(".zy-item");
        const on = NotesUX.mToggle("xc", item.dataset.g, item.dataset.t);
        btn.classList.toggle("on", on);
        btn.setAttribute("aria-pressed", on ? "true" : "false");
        btn.textContent = on ? "✓ 已掌握" : "待复习";
        if (onlyTodo && on) { draw($("#xcQ").value); return; }
        syncProg();
      };
    });
    // L-2 自测：点选项即判，答案与解析自动展开
    $$(".nx-quiz", el).forEach(box => {
      const ans = box.querySelector(".xc-quiz-ans");
      const askBtn = box.querySelector(".xc-quiz-btn");
      const answer = box.dataset.a;
      const reveal = () => { if (ans) ans.hidden = false; if (askBtn) askBtn.hidden = true; };
      $$(".nx-opt", box).forEach(opt => {
        opt.onclick = () => {
          const item = box.closest(".zy-item");
          const letter = opt.dataset.l;
          NotesUX.qSet(item.dataset.g, item.dataset.t, +box.dataset.qi, letter);
          $$(".nx-opt", box).forEach(o => {
            o.disabled = true;
            if (o.dataset.l === answer) o.classList.add("ok");
            else if (o.dataset.l === letter) o.classList.add("bad");
          });
          const v = document.createElement("div");
          v.className = "nx-verdict " + (letter === answer ? "ok" : "bad");
          v.textContent = letter === answer ? `✓ 选 ${letter}，答对` : `✗ 选 ${letter}，正确答案 ${answer}`;
          if (ans) ans.insertBefore(v, ans.firstChild);
          reveal();
        };
      });
      if (askBtn) askBtn.onclick = reveal;
    });
    $$(".nx-ex-btn", el).forEach(btn => {
      const box = btn.closest(".nx-ex");
      btn.dataset.n = String(box.querySelectorAll(".nx-ex-item").length);
      btn.onclick = () => {
        const b = box.querySelector(".nx-ex-body");
        b.hidden = !b.hidden;
        btn.setAttribute("aria-expanded", b.hidden ? "false" : "true");
        btn.textContent = (b.hidden ? "真题范例 " : "收起范例 ") + btn.dataset.n + " 例";
      };
    });
    $$(".nx-drill", el).forEach(btn => {
      btn.onclick = () => NotesUX.drillXc(btn.dataset.g, btn.dataset.t);
    });
    $$(".xc-toggle", el).forEach(btn => {
      btn.onclick = () => {
        const card = btn.closest(".card");
        const items = [...card.querySelectorAll(".zy-body")];
        const secs = [...card.querySelectorAll(".xc-sec-body")];
        const expand = items.some(b => b.hidden);
        items.forEach(b => { b.hidden = !expand; });
        secs.forEach(b => { b.hidden = !expand; });
        [...card.querySelectorAll(".xc-sec-desc")].forEach(d => { d.hidden = !expand; });
        [...card.querySelectorAll(".xc-sec-head")].forEach(h => h.setAttribute("aria-expanded", expand ? "true" : "false"));
        [...card.querySelectorAll(".xc-sec-arrow")].forEach(a => { a.textContent = expand ? "▴" : "▾"; });
        [...card.querySelectorAll(".nx-title")].forEach(t => t.setAttribute("aria-expanded", expand ? "true" : "false"));
        [...card.querySelectorAll(".nx-arrow")].forEach(a => { a.textContent = expand ? "▴" : "▾"; });
        btn.textContent = expand ? "收起全部" : "展开全部";
      };
    });
    NotesUX.bindKeys(el);
    if (k) NotesUX.pulseFirst();
  };

  $("#xcTodo").onclick = () => {
    onlyTodo = !onlyTodo;
    NotesUX.uiSet("xc", { todo: onlyTodo });
    draw($("#xcQ").value);
  };
  $("#xcHot").onclick = () => {
    onlyHot = !onlyHot;
    NotesUX.uiSet("xc", { hot: onlyHot });
    draw($("#xcQ").value);
  };
  $("#xcQ").oninput = e => draw(e.target.value);
  draw("");
  NotesUX.bindTop();
}

/* ---------- 申论速查手册（与行测速查同构，去掉选择题） ---------- */

async function renderSlNotes() {
  const st = NotesUX.uiGet("sl");
  view.innerHTML = `
    <div class="page-head">
      <h2>申论速查</h2>
      <p class="muted">申论六个模块 · 点大框进入该模块，模块内按分类分层；点「看框架」再展开</p>
    </div>
    <div class="card">
      <label class="nx-label" for="slQ">搜索申论考点</label>
      <input id="slQ" type="search" aria-label="搜索申论考点：标题、正文、答题提示、真题范例"
        placeholder="搜索考点标题、正文或提示…" style="width:100%">
      <div class="nx-flt-row">
        <span class="nx-meta" id="slMeta" aria-live="polite"></span>
        <button type="button" class="btn btn-ghost nx-flt" id="slTodo" aria-pressed="false">只看未掌握</button>
        <button type="button" class="btn btn-ghost nx-flt" id="slDemo" aria-pressed="false">只看有范例</button>
      </div>
    </div>
    <div class="card" id="slToc" style="padding:10px 12px"></div>
    <div id="slBody"></div>
    ${NotesUX.topBtnHtml}`;

  const body = $("#slBody");
  const toc = $("#slToc");
  const meta = $("#slMeta");

  let data, weak;
  try {
    const [r, w] = await Promise.all([api("/api/sl/notes"), NotesUX.weakLoad()]);
    data = r.data;
    weak = w;
  } catch (e) {
    body.innerHTML = `
      <div class="card">
        <h3>申论速查加载失败</h3>
        <p class="muted">${esc(String((e && e.message) || e))}</p>
        <button class="btn btn-primary" id="slRetry">重试</button>
      </div>`;
    toc.innerHTML = "";
    $("#slRetry").onclick = () => renderSlNotes();
    return;
  }
  const groups = (data && data.groups) || [];
  const MI = (g, s) => ModuleIcon.html(g.key, s)
    || `<b style="color:var(--cinnabar);font-weight:600">${esc(g.icon)}</b>`;

  const sectionsOf = g => {
    if (!g.sections || !g.sections.length) return [{ key: "", name: "", desc: "", points: g.points }];
    const map = new Map(g.sections.map(s => [s.key, { ...s, points: [] }]));
    g.points.forEach(p => {
      const s = map.get(p.section);
      if (s) s.points.push(p);
    });
    return [...map.values()].filter(s => s.points.length);
  };

  // S-5 记忆
  let slSel = groups.some(g => g.key === st.group) ? st.group : "";
  let onlyTodo = !!st.todo;
  let onlyDemo = !!st.hot;     // 申论没有频次数据，「高频」位留给「有真题范例」
  let SECS = Object.assign({}, st.secs || {});
  let terms = [];
  let hitMap = {};

  // C-4 提示分型：申论以采分点为主
  const TIP_KINDS = [["易错", "⚠ 易错点"], ["采分", "◎ 采分点"], ["时间", "⏱ 时间提醒"]];
  const tipsHtml = p => {
    if (!p.tips || !p.tips.length) return "";
    const kinds = p.tip_kinds || [];
    const buckets = { 易错: [], 采分: [], 时间: [] };
    p.tips.forEach((t, i) => {
      const kd = buckets[kinds[i]] ? kinds[i] : "易错";
      buckets[kd].push(t);
    });
    return TIP_KINDS.filter(([kd]) => buckets[kd].length).map(([kd, label]) => `
      <div class="nx-tips nx-tips-${kd}">
        <b>${label}</b>
        <ul class="md-list">${buckets[kd].map(t => `<li>${NotesUX.markEsc(t, terms)}</li>`).join("")}</ul>
      </div>`).join("");
  };

  const examplesHtml = p => {
    const exs = p.examples || [];
    if (!exs.length) return "";
    return `
      <div class="nx-ex">
        <button type="button" class="nx-ex-btn" aria-expanded="false">${UiIcon.html("paper", 13)}真题范例 ${exs.length} 例（点开看要点）</button>
        <div class="nx-ex-body" hidden>
          ${exs.map(ex => `
            <div class="nx-ex-item">
              <div class="nx-ex-q">${NotesUX.markEsc(ex.q, terms)}</div>
              <ul class="md-list">${(ex.points || []).map(x => `<li>${NotesUX.markEsc(x, terms)}</li>`).join("")}</ul>
            </div>`).join("")}
          ${data.example_note ? `<p class="nx-ex-note">${esc(data.example_note)}</p>` : ""}
        </div>
      </div>`;
  };

  const pointHtml = (g, p) => {
    const done = NotesUX.mDone("sl", g.key, p.title);
    const wk = NotesUX.weakOf(weak, "sl", g.key, p.title);
    const hits = hitMap[`${g.key}|${p.title}`] || 0;
    const exs = p.examples || [];
    return `
      <div class="sl-item nx-point" data-g="${esc(g.key)}" data-t="${esc(p.title)}"${hits ? ` data-nx-hit="1"` : ""}>
        <div class="sl-head">
          <button type="button" class="nx-title" aria-expanded="false">
            <b>${NotesUX.markEsc(p.title, terms)}</b>
            ${exs.length ? `<span class="nx-demo" title="已挂真题范例">范例 ${exs.length}</span>` : ""}
            ${wk ? `<span class="nx-weak" title="AI 批改扣分点映射到本考点的次数">扣 ${wk > 999 ? "999+" : wk} 次</span>` : ""}
            <span class="nx-cta">看框架</span>
            <span class="nx-arrow" aria-hidden="true">▾</span>
          </button>
          <button type="button" class="nx-master${done ? " on" : ""}" aria-pressed="${done ? "true" : "false"}"
            title="标记掌握度（只存本机）">${done ? "✓ 已掌握" : "待复习"}</button>
        </div>
        <div class="sl-body" hidden>
          <div class="nx-selftest">
            <span>先想后看：想好再看框架</span>
            <button type="button" class="nx-yes" data-v="1">✓ 我会</button>
            <button type="button" class="nx-yes" data-v="0">✗ 还不会</button>
          </div>
          ${md(p.body)}
          ${tipsHtml(p)}
          ${examplesHtml(p)}
          <div class="nx-foot">
            <a class="btn btn-ghost nx-link" href="#/essay">综应方法论 →</a>
            <a class="btn btn-ghost nx-link" href="#/grade">去 AI 批改 →</a>
          </div>
        </div>
      </div>`;
  };

  // 目录：六个大框按钮（两列三行），点一次进入该模块，再点一次返回入口页
  const TOC_BTN = "display:flex;flex-direction:column;gap:4px;text-align:left;padding:12px 13px;border:1px solid var(--line);"
    + "border-radius:14px;background:rgba(178,58,48,.02);cursor:pointer;min-height:104px;position:relative;width:100%";
  const TOC_ON = TOC_BTN + ";border-color:var(--cinnabar);background:rgba(178,58,48,.07)";
  const drawToc = counts => {
    if (!groups.length) { toc.innerHTML = ""; return; }
    const pr = NotesUX.mProg("sl", groups);
    const total = groups.reduce((s, g) => s + (counts[g.key] === undefined ? g.points.length : counts[g.key]), 0);
    toc.innerHTML = `
      <div class="nx-toc-head">
        <b>六个模块</b>
        <span class="nx-toc-desc">点大框进入该模块，再点一次返回入口页 · 本页 ${total} 个考点</span>
        <span class="nx-prog" aria-label="掌握进度">已掌握 <b id="slProgDone">${pr.done}</b> / ${pr.total}</span>
      </div>
      <div style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px">
        ${groups.map((g, gi) => {
          const n = counts[g.key] === undefined ? g.points.length : counts[g.key];
          const on = g.key === slSel;
          const gp = NotesUX.mProg("sl", [g]);
          return `<button type="button" class="sl-toc" data-g="${esc(g.key)}" aria-pressed="${on ? "true" : "false"}"
            style="${on ? TOC_ON : TOC_BTN}">
            <span class="nx-no" aria-hidden="true" style="position:absolute;top:8px;right:10px">${String(gi + 1).padStart(2, "0")}</span>
            <span style="font-size:calc(14px * var(--fs));font-weight:600;color:${on ? "var(--cinnabar)" : "var(--ink)"};display:flex;align-items:center;gap:5px;padding-right:18px">
              ${MI(g, 22)}${esc(g.name)}
              <span class="muted" style="font-size:calc(11.5px * var(--fs));font-weight:400">${n}</span>
            </span>
            <span class="muted" style="font-size:calc(11.5px * var(--fs));line-height:1.55">${esc(g.desc)}</span>
            <span class="nx-toc-prog">掌握 ${gp.done}/${gp.total}</span></button>`;
        }).join("")}
      </div>`;
    $$(".sl-toc", toc).forEach(a => {
      a.onclick = () => {
        const key = a.dataset.g;
        if (key === slSel && !$("#slQ").value.trim()) slSel = "";
        else { slSel = key; $("#slQ").value = ""; }
        NotesUX.uiSet("sl", { group: slSel });
        draw("");
        body.scrollIntoView({ behavior: "smooth", block: "start" });
      };
    });
  };

  const syncProg = () => {
    const pr = NotesUX.mProg("sl", groups);
    const el = $("#slProgDone");
    if (el) el.textContent = pr.done;
    $$(".sl-toc", toc).forEach(a => {
      const g = groups.find(x => x.key === a.dataset.g);
      const s = a.querySelector(".nx-toc-prog");
      if (g && s) { const gp = NotesUX.mProg("sl", [g]); s.textContent = `掌握 ${gp.done} / ${gp.total}`; }
    });
  };

  const draw = kw => {
    const k = (kw || "").trim().toLowerCase();
    terms = NotesUX.synOf(k);
    hitMap = {};
    const matchPoint = p => {
      if (!k) return true;
      if (p.title.toLowerCase().includes(k)) return true;
      if ((p.body || "").toLowerCase().includes(k)) return true;
      if ((p.tips || []).some(t => String(t).toLowerCase().includes(k))) return true;
      return NotesUX.inPoint(p, terms);
    };
    const shown = groups.map(g => ({
      ...g,
      points: g.points.filter(p => {
        if (onlyTodo && NotesUX.mDone("sl", g.key, p.title)) return false;
        if (onlyDemo && !(p.examples || []).length) return false;
        return matchPoint(p);
      }),
    })).filter(g => g.points.length);
    groups.forEach(g => g.points.forEach(p => {
      const n = NotesUX.countPoint(p, terms);
      if (n) hitMap[`${g.key}|${p.title}`] = n;
    }));
    const counts = {};
    groups.forEach(g => {
      const m = shown.find(s => s.key === g.key);
      counts[g.key] = m ? m.points.length : 0;
    });
    drawToc(counts);
    const hitN = shown.reduce((s, g) => s + g.points.length, 0);
    const pr = NotesUX.mProg("sl", groups);
    if (k) meta.textContent = `命中 ${hitN} 个考点${onlyTodo || onlyDemo ? "（已叠加筛选）" : ""}`;
    else meta.textContent = `共 ${groups.reduce((s, g) => s + g.points.length, 0)} 个考点 · 掌握 ${pr.done}/${pr.total}`;
    $("#slTodo").setAttribute("aria-pressed", onlyTodo ? "true" : "false");
    $("#slDemo").setAttribute("aria-pressed", onlyDemo ? "true" : "false");
    $("#slTodo").classList.toggle("on", onlyTodo);
    $("#slDemo").classList.toggle("on", onlyDemo);
    const el = body;
    if (!shown.length) {
      el.innerHTML = `<div class="card muted" style="text-align:center;padding:18px">没有匹配「${esc(kw)}」的考点${
        onlyTodo || onlyDemo ? "（可先关掉筛选）" : ""}</div>`;
      return;
    }
    if (!k && !slSel) {
      const total = groups.reduce((s, g) => s + g.points.length, 0);
      const demoN = groups.reduce((s, g) => s + g.points.filter(p => (p.examples || []).length).length, 0);
      el.innerHTML = `<div class="card">
        <h3 class="sec">申论速查 · 六个模块</h3>
        <p class="muted" style="margin:0 0 6px;font-size:calc(12.5px * var(--fs))">
          共 ${groups.length} 个模块、${total} 个考点。点上方大框进入对应模块；再点一次同一模块可回到本页。</p>
        <div class="nx-entry-bar">
          <span>掌握度 <b>${pr.done}</b> / ${pr.total}</span>
          <span class="nx-bar"><i style="width:${pr.total ? Math.round(pr.done / pr.total * 100) : 0}%"></i></span>
          <span class="muted">真题范例 ${demoN} 个考点</span>
        </div>
        ${groups.map(g => `<div style="padding:8px 0;border-top:1px solid var(--line-soft)">
          <div style="display:flex;align-items:center;gap:8px;font-size:calc(13px * var(--fs))">
            ${MI(g, 20)}<b>${esc(g.name)}</b>
            <span class="muted" style="margin-left:auto;white-space:nowrap;font-size:calc(11.5px * var(--fs))">${(g.sections || []).length} 分类 · ${g.points.length} 考点</span>
          </div>
          <div class="muted" style="font-size:calc(11.5px * var(--fs));margin-top:2px">${esc(g.desc)}</div>
        </div>`).join("")}
      </div>`;
      return;
    }
    // 筛选只作用在 shown 上；选中模块被筛空时留在模块内，给可回退的空态
    const sel = k ? null : shown.find(g => g.key === slSel);
    if (!k && !sel) {
      el.innerHTML = `<div class="card muted" style="text-align:center;padding:18px">
        「${esc((groups.find(g => g.key === slSel) || {}).name || "")}」在当前筛选下没有考点
        <button type="button" class="btn btn-ghost sl-back" style="margin-left:8px">← 返回六个模块</button></div>`;
      const back = el.querySelector(".sl-back");
      if (back) back.onclick = () => { slSel = ""; NotesUX.uiSet("sl", { group: "" }); draw(""); };
      return;
    }
    const list = k ? shown : [sel];
    const prefix = k ? "" : `<div style="margin:0 0 8px"><button class="btn btn-ghost sl-back" style="font-size:calc(12px * var(--fs));padding:4px 12px">← 返回六个模块</button></div>`;
    el.innerHTML = prefix + list.map(g => {
      const secs = sectionsOf(g);
      return `
      <div class="card" id="sl-${esc(g.key)}">
        <h3 class="sec">${MI(g, 22)} ${esc(g.name)} · ${g.points.length} 点
          <button class="btn btn-ghost sl-toggle" style="float:right;font-size:calc(12px * var(--fs));padding:1px 9px">展开全部</button></h3>
        <p class="muted" style="margin:0 0 4px;font-size:calc(12.5px * var(--fs))">${esc(g.desc)}</p>
        ${secs.map(s => {
          const open = !!SECS[`${g.key}|${s.key}`];
          const sd = s.points.filter(p => NotesUX.mDone("sl", g.key, p.title)).length;
          return `
          <div class="sl-sec" id="sl-${esc(g.key)}-${esc(s.key)}">
            ${s.name ? `
            <div class="sl-sec-head" role="button" tabindex="0" aria-expanded="${k || open ? "true" : "false"}" style="display:flex;align-items:center;gap:8px;margin:10px 0 0;padding:6px 9px;background:rgba(178,58,48,.05);border-left:3px solid var(--cinnabar);cursor:pointer">
              <b style="font-size:calc(13px * var(--fs))">${esc(s.name)}</b>
              <span class="muted" style="font-size:calc(11.5px * var(--fs))">${s.points.length} 点</span>
              <span class="nx-sec-prog">掌握 ${sd}/${s.points.length}</span>
              <span class="sl-sec-arrow muted" style="margin-left:auto">${k ? "▴" : "▾"}</span>
            </div>
            <p class="sl-sec-desc muted"${k ? "" : " hidden"} style="margin:0;padding:2px 2px 2px 9px;font-size:calc(11.5px * var(--fs))">${esc(s.desc)}</p>` : ""}
            <div class="sl-sec-body"${k ? "" : " hidden"}>
              ${s.points.map(p => pointHtml(g, p)).join("")}
            </div>
          </div>`;
        }).join("")}
      </div>`;
    }).join("");
    const back = el.querySelector(".sl-back");
    if (back) back.onclick = () => {
      slSel = "";
      NotesUX.uiSet("sl", { group: "" });
      draw("");
      body.scrollIntoView({ behavior: "smooth", block: "start" });
    };
    // S-5 恢复上次展开的分类
    Object.keys(SECS).forEach(kk => {
      if (!SECS[kk]) return;
      const sec = document.getElementById(`sl-${kk.replace("|", "-")}`);
      if (!sec) return;
      const b = sec.querySelector(".sl-sec-body");
      if (!b) return;
      b.hidden = false;
      const desc = sec.querySelector(".sl-sec-desc");
      if (desc) desc.hidden = false;
      const ar = sec.querySelector(".sl-sec-arrow");
      if (ar) ar.textContent = "▴";
      const h = sec.querySelector(".sl-sec-head");
      if (h) h.setAttribute("aria-expanded", "true");
    });
    $$(".sl-sec-head", el).forEach(h => {
      h.onclick = () => {
        const sec = h.closest(".sl-sec");
        const b = sec.querySelector(".sl-sec-body");
        const desc = sec.querySelector(".sl-sec-desc");
        b.hidden = !b.hidden;
        if (desc) desc.hidden = b.hidden;
        const ar = h.querySelector(".sl-sec-arrow");
        if (ar) ar.textContent = b.hidden ? "▾" : "▴";
        h.setAttribute("aria-expanded", b.hidden ? "false" : "true");
        const gk = ((sec.closest(".card") || {}).id || "").replace(/^sl-/, "");
        const sk = (sec.id || "").replace(`sl-${gk}-`, "");
        const kk = `${gk}|${sk}`;
        if (b.hidden) delete SECS[kk]; else SECS[kk] = 1;
        NotesUX.uiSet("sl", { secs: SECS });
      };
    });
    // L-2 先想后看
    $$(".nx-title", el).forEach(btn => {
      btn.onclick = () => {
        const item = btn.closest(".sl-item");
        const b = item.querySelector(".sl-body");
        b.hidden = !b.hidden;
        btn.setAttribute("aria-expanded", b.hidden ? "false" : "true");
        const ar = btn.querySelector(".nx-arrow");
        if (ar) ar.textContent = b.hidden ? "▾" : "▴";
        const cta = btn.querySelector(".nx-cta");
        if (cta) cta.textContent = b.hidden ? "看框架" : "收起";
      };
    });
    $$(".nx-master", el).forEach(btn => {
      btn.onclick = e => {
        e.stopPropagation();
        const item = btn.closest(".sl-item");
        const on = NotesUX.mToggle("sl", item.dataset.g, item.dataset.t);
        btn.classList.toggle("on", on);
        btn.setAttribute("aria-pressed", on ? "true" : "false");
        btn.textContent = on ? "✓ 已掌握" : "待复习";
        if (onlyTodo && on) { draw($("#slQ").value); return; }
        syncProg();
      };
    });
    // 自评「会 / 不会」→ 直接回写掌握度
    $$(".nx-selftest .nx-yes", el).forEach(btn => {
      btn.onclick = () => {
        const item = btn.closest(".sl-item");
        const on = btn.dataset.v === "1";
        NotesUX.mSet("sl", item.dataset.g, item.dataset.t, on);
        const m = item.querySelector(".nx-master");
        if (m) {
          m.classList.toggle("on", on);
          m.setAttribute("aria-pressed", on ? "true" : "false");
          m.textContent = on ? "✓ 已掌握" : "待复习";
        }
        if (onlyTodo && on) { draw($("#slQ").value); return; }
        syncProg();
      };
    });
    $$(".nx-ex-btn", el).forEach(btn => {
      const box = btn.closest(".nx-ex");
      btn.dataset.n = String(box.querySelectorAll(".nx-ex-item").length);
      btn.onclick = () => {
        const b = box.querySelector(".nx-ex-body");
        b.hidden = !b.hidden;
        btn.setAttribute("aria-expanded", b.hidden ? "false" : "true");
        btn.textContent = (b.hidden ? "真题范例 " : "收起范例 ") + btn.dataset.n + " 例";
      };
    });
    $$(".sl-toggle", el).forEach(btn => {
      btn.onclick = () => {
        const card = btn.closest(".card");
        const items = [...card.querySelectorAll(".sl-body")];
        const secs = [...card.querySelectorAll(".sl-sec-body")];
        const expand = items.some(b => b.hidden);
        items.forEach(b => { b.hidden = !expand; });
        secs.forEach(b => { b.hidden = !expand; });
        [...card.querySelectorAll(".sl-sec-desc")].forEach(d => { d.hidden = !expand; });
        [...card.querySelectorAll(".sl-sec-head")].forEach(h => h.setAttribute("aria-expanded", expand ? "true" : "false"));
        [...card.querySelectorAll(".sl-sec-arrow")].forEach(a => { a.textContent = expand ? "▴" : "▾"; });
        [...card.querySelectorAll(".nx-title")].forEach(t => t.setAttribute("aria-expanded", expand ? "true" : "false"));
        [...card.querySelectorAll(".nx-arrow")].forEach(a => { a.textContent = expand ? "▴" : "▾"; });
        [...card.querySelectorAll(".nx-cta")].forEach(c => { c.textContent = expand ? "收起" : "看框架"; });
        btn.textContent = expand ? "收起全部" : "展开全部";
      };
    });
    NotesUX.bindKeys(el);
    if (k) NotesUX.pulseFirst();
  };

  $("#slTodo").onclick = () => {
    onlyTodo = !onlyTodo;
    NotesUX.uiSet("sl", { todo: onlyTodo });
    draw($("#slQ").value);
  };
  $("#slDemo").onclick = () => {
    onlyDemo = !onlyDemo;
    NotesUX.uiSet("sl", { hot: onlyDemo });
    draw($("#slQ").value);
  };
  $("#slQ").oninput = e => draw(e.target.value);
  draw("");
  NotesUX.bindTop();
}

/* ---------- 知识点综合（PDF 批量整理成果） ---------- */

async function renderKb() {
  view.innerHTML = `
    <div class="page-head">
      <h2>知识点综合</h2>
      <p class="muted">政治理论 · 常识判断 · 思维导图，按模块整理，支持全文搜索</p>
    </div>
    <div class="card"><input id="kbQ" type="search" placeholder="搜索知识点标题或正文…" style="width:100%"></div>
    <div class="card" id="kbMods" style="padding:10px 12px"></div>
    <div id="kbBody"></div>`;

  const state = { module: "", q: "", page: 1, total: 0, items: [] };
  let mods = [];
  try {
    mods = (await api("/api/kb/modules")).items || [];
  } catch (e) {
    $("#kbMods").innerHTML = "";
    $("#kbBody").innerHTML = `
      <div class="card">
        <h3>知识点加载失败</h3>
        <p class="muted">${esc(String((e && e.message) || e))}</p>
        <button class="btn btn-primary" id="kbRetry">重试</button>
      </div>`;
    $("#kbRetry").onclick = () => renderKb();
    return;
  }

  const chip = (m, active) => `<a href="javascript:void(0)" class="kb-mod" data-k="${esc(m.key)}"
    style="display:inline-flex;align-items:center;gap:5px;padding:4px 10px;border-radius:14px;text-decoration:none;
      border:1px solid ${active ? "var(--cinnabar)" : "var(--line-soft)"};
      background:${active ? "var(--cinnabar)" : "transparent"};
      color:${active ? "#fff" : "var(--ink-2)"};font-size:calc(12.5px * var(--fs))">
      ${esc(m.name)}<span style="opacity:.72">${m.count}</span></a>`;

  const drawMods = () => {
    const all = mods.reduce((s, m) => s + m.count, 0);
    const list = [{ key: "", name: "全部", count: all }].concat(mods);
    $("#kbMods").innerHTML = `
      <div class="muted" style="font-size:calc(12px * var(--fs));margin-bottom:6px">模块 · 共 ${all} 个知识点</div>
      <div style="display:flex;flex-wrap:wrap;gap:6px">${list.map(m => chip(m, m.key === state.module)).join("")}</div>`;
    [...$("#kbMods").querySelectorAll(".kb-mod")].forEach(a => {
      a.onclick = () => { state.module = a.dataset.k; state.page = 1; drawMods(); load(false); };
    });
  };

  const openItem = async (box) => {
    const bd = box.querySelector(".kb-bd");
    const arrow = box.querySelector(".kb-hd span");
    if (!bd.dataset.loaded) {
      bd.innerHTML = `<p class="muted">加载中…</p>`;
      try {
        const r = await api("/api/kb/item/" + box.dataset.id);
        bd.innerHTML = `<div style="white-space:pre-wrap">${esc(r.data.body)}</div>
          <p class="muted" style="margin:8px 0 0;font-size:calc(11.5px * var(--fs))">原文：${esc(r.data.source)}</p>`;
        bd.dataset.loaded = "1";
      } catch (e) {
        bd.innerHTML = `<p class="muted">加载失败：${esc(String((e && e.message) || e))}</p>`;
      }
    }
    bd.hidden = !bd.hidden;
    if (arrow) arrow.textContent = bd.hidden ? "▾" : "▴";
  };

  const bindItems = el => {
    [...el.querySelectorAll(".kb-item")].forEach(box => {
      box.querySelector(".kb-hd").onclick = () => openItem(box);
    });
    const more = el.querySelector("#kbMore");
    if (more) more.onclick = () => load(true);
  };

  const renderList = (items, total, append) => {
    const el = $("#kbBody");
    const html = items.map(it => `
      <div class="card kb-item" data-id="${esc(it.id)}" style="padding:12px 14px">
        <div class="kb-hd" style="display:flex;justify-content:space-between;gap:10px;cursor:pointer">
          <b style="font-size:calc(14.5px * var(--fs));line-height:1.45">${esc(it.title)}</b>
          <span class="muted" style="white-space:nowrap">▾</span>
        </div>
        <div class="muted" style="font-size:calc(12px * var(--fs));margin-top:4px">${esc(it.module_name)} · ${esc(it.source.replace(/\\.pdf$/i, ""))}${it.quality === "ocr" ? ` <span style="color:#a9862f">· OCR 整理，个别字词可能有误</span>` : ""}</div>
        ${state.q ? `<div style="font-size:calc(12.5px * var(--fs));color:var(--ink-2);margin-top:6px">${esc(it.snippet)}</div>` : ""}
        <div class="kb-bd" hidden style="margin-top:8px;font-size:calc(13.5px * var(--fs));line-height:1.75;color:var(--ink-2)"></div>
      </div>`).join("");
    if (append) {
      const old = el.querySelector("#kbMore");
      if (old) old.remove();
      el.insertAdjacentHTML("beforeend", html);
    } else {
      el.innerHTML = html || `<div class="card muted" style="text-align:center;padding:18px">${state.q ? `没有匹配「${esc(state.q)}」的知识点` : "该模块暂无内容"}</div>`;
    }
    const loaded = state.items.length;
    if (loaded < total) {
      el.insertAdjacentHTML("beforeend", `<button class="btn" id="kbMore" style="width:100%;margin:10px 0">加载更多（已显示 ${loaded}/${total}）</button>`);
    }
    bindItems(el);
  };

  const load = async (append) => {
    if (append) state.page += 1;
    const qs = new URLSearchParams({ q: state.q, module: state.module, page: String(state.page), size: "20" });
    try {
      const r = await api("/api/kb/list?" + qs.toString());
      state.total = r.total;
      state.items = append ? state.items.concat(r.items) : r.items;
      renderList(r.items, r.total, append);
    } catch (e) {
      $("#kbBody").innerHTML = `<div class="card muted" style="text-align:center;padding:18px">加载失败：${esc(String((e && e.message) || e))}</div>`;
    }
  };

  let timer = null;
  $("#kbQ").oninput = e => {
    clearTimeout(timer);
    const v = e.target.value;
    timer = setTimeout(() => { state.q = v.trim(); state.page = 1; load(false); }, 260);
  };

  drawMods();
  load(false);
}

/* =====================================================
   题单分享与好友 PK（功能 3.3 · 移动端）
   分享码自包含题目 id 列表（见 app/share.py）：跨设备可用、零后端、不传题库。
   路由：#/share（生成 / 打开 / 我的）  #/share/<code>（打开指定题单）
===================================================== */

let LAST_PAPER = null;   // 最近一卷结果 { ids, title, total, ok, ms }，供「分享这组题」

function _nick() {
  try { return (localStorage.getItem("goshore_nick") || "").trim(); } catch (e) { return ""; }
}
function _setNick(v) {
  try { localStorage.setItem("goshore_nick", String(v || "").trim().slice(0, 16)); } catch (e) {}
}

async function _copyText(txt, btn) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(txt);
    } else {
      const ta = document.createElement("textarea");
      ta.value = txt; ta.style.cssText = "position:fixed;top:-1000px;opacity:0";
      document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove();
    }
    toast("已复制到剪贴板");
    if (btn) { const old = btn.textContent; btn.textContent = "已复制"; setTimeout(() => { btn.textContent = old; }, 1200); }
  } catch (e) { toast("复制失败，请手动选中复制"); }
}

/** 分享链接基址：手机 WebView 的 location.origin 常是 127.0.0.1，优先用后端配置的局域网地址 */
function _shareBase() {
  const base = Pref.get("shareBase", "");
  return String(base || location.origin || "").replace(/\/$/, "");
}

function pkTable(records, myId) {
  if (!records || !records.length) {
    return `<div class="muted" style="padding:10px 0;font-size:calc(13px * var(--fs))">还没有人提交成绩，做第一个上榜的人。</div>`;
  }
  return `<table class="pk-table">
    <tr><th>#</th><th>昵称</th><th>成绩</th><th>用时</th></tr>
    ${records.map((r, i) => {
      const rate = r.total ? Math.round(r.ok / r.total * 100) : 0;
      const sec = Math.round((r.ms || 0) / 1000);
      return `<tr class="${myId && r.id === myId ? "me" : ""}">
        <td>${i + 1}</td><td>${esc(r.who || "匿名")}</td>
        <td>${r.ok}/${r.total} · ${rate}%</td>
        <td>${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, "0")}</td></tr>`;
    }).join("")}
  </table>`;
}

/** 系统分享面板（Android 原生桥）：把分享链接发给微信 / QQ */
function _sysShare(url, title) {
  const native = window.native;
  if (native && native.saveTextFile) {
    try {
      const name = `上岸题单-${Date.now()}.txt`;
      const r = native.saveTextFile(name, `${title || "上岸题单"}\n${url}`, "text/plain");
      if (typeof r === "string" && !r.startsWith("ERROR")) {
        if (native.shareFile) native.shareFile(r);
        return true;
      }
    } catch (e) { /* 回退到复制 */ }
  }
  return false;
}

async function renderShareOpen(code) {
  let r;
  try {
    r = await api("/api/share/open", { code });
  } catch (e) {
    view.innerHTML = `<div class="card">
      <h3 class="sec">分享题单</h3>
      <p style="color:var(--cinnabar);font-weight:600">分享码无效或已损坏</p>
      <p class="muted" style="font-size:calc(13px * var(--fs))">${esc(String(e.message || e))}</p>
      <button class="btn btn-block" onclick="location.hash='#/share'">返回分享页</button></div>`;
    return;
  }
  let pk = { records: [], best: null };
  try { pk = await api(`/api/pk/${encodeURIComponent(code)}`); } catch (e) { /* 忽略 */ }

  view.innerHTML = `
    <div class="card">
      <h3 class="sec">${esc(r.title || "分享题单")}</h3>
      <div class="muted" style="font-size:calc(13px * var(--fs));margin-bottom:8px">${r.author ? `来自 ${esc(r.author)} · ` : ""}共 ${r.total} 题${
        r.missing ? `（本机题库缺少 ${r.missing} 题，已自动跳过）` : ""}</div>
      ${r.result ? `<div class="pk-vs">
        <div class="pk-side">
          <div class="pk-k">对方成绩</div>
          <div class="pk-v">${r.result.ok}/${r.result.total} · ${r.result.total ? Math.round(r.result.ok / r.result.total * 100) : 0}%</div>
          <div class="pk-s">用时 ${Math.floor((r.result.ms || 0) / 60000)} 分 ${Math.round((r.result.ms || 0) % 60000 / 1000)} 秒</div>
        </div>
        <div class="pk-x">VS</div>
        <div class="pk-side">
          <div class="pk-k">你的成绩</div>
          <div class="pk-v" id="myScore">未挑战</div>
          <div class="pk-s" id="mySub">点下方开始计时作答</div>
        </div>
      </div>` : ""}
      <div class="field" style="margin-top:12px">
        <label for="pkNick">昵称（用于 PK 榜）</label>
        <input id="pkNick" maxlength="16" value="${esc(_nick())}" placeholder="如：小明">
      </div>
      <button class="btn btn-primary btn-block" id="shareGo" ${r.ids.length ? "" : "disabled"}>开始挑战（考场模式）</button>
      <div class="cfg-inline" style="margin-top:8px;display:flex;gap:8px">
        <button class="btn btn-sm" id="shareCopy" style="flex:1">复制链接</button>
        <button class="btn btn-sm" id="shareSys" style="flex:1">分享给好友</button>
        <button class="btn btn-sm" id="shareBack" style="flex:1">返回</button>
      </div>
      <div class="muted" style="font-size:calc(12.5px * var(--fs));margin-top:8px">
        挑战按考场模式进行：全屏作答 + 答题卡，交卷后统一判分，成绩自动上榜。
      </div>
    </div>
    <div class="card" id="pkBox">
      <h3 class="sec">PK 榜</h3>
      ${pkTable(pk.records, null)}
    </div>`;

  const url = `${_shareBase()}/#/share/${code}`;
  const nickEl = $("#pkNick");
  if (nickEl) nickEl.oninput = () => _setNick(nickEl.value);
  $("#shareCopy").onclick = () => _copyText(url, $("#shareCopy"));
  $("#shareSys").onclick = () => { if (!_sysShare(url, r.title)) _copyText(url, $("#shareSys")); };
  $("#shareBack").onclick = () => (location.hash = "#/share");
  $("#shareGo").onclick = () => {
    if (!r.ids.length) return;
    _setNick($("#pkNick").value);
    runPaper(r.ids, {
      title: r.title || "分享题单",
      examMode: true,
      minutes: Math.max(5, Math.round(r.ids.length * 1.2)),
      exitHash: `#/share/${code}`,
      onFinish: async (res) => {
        try {
          const out = await api("/api/pk/submit", {
            code, who: _nick(), total: res.total, ok: res.ok, ms: res.ms,
          });
          PK_LAST = { code, res: out };
          toast(`✅ 成绩已上榜：${res.ok}/${res.total}`);
        } catch (e) { toast("成绩提交失败：" + e.message); }
      },
    });
  };
}

let PK_LAST = null;   // 最近一次上榜结果 { code, res }，回到分享页时提示

async function renderShare(code = "") {
  if (code) return renderShareOpen(code);

  const [wrongRes, markRes, mineRes] = await Promise.all([
    api("/api/wrong-book").catch(() => ({ items: [] })),
    api("/api/marks").catch(() => ({ items: [] })),
    api("/api/share/list").catch(() => ({ items: [] })),
  ]);
  const wrongIds = (wrongRes.items || []).slice(0, 20).map(w => w.id);
  const markIds = (markRes.items || []).slice(0, 20).map(m => m.id);
  const mine = mineRes.items || [];

  view.innerHTML = `
    <div class="card">
      <h3 class="sec">打开别人的题单</h3>
      <div class="field" style="margin-top:6px">
        <input id="shareCode" placeholder="粘贴分享码或链接，如 …/#/share/xxxx">
      </div>
      <button class="btn btn-primary btn-block" id="shareOpen">打开题单</button>
    </div>

    <div class="card">
      <h3 class="sec">生成分享码</h3>
      <div class="muted" style="font-size:calc(12.5px * var(--fs));margin-bottom:8px">把一组题打包成分享码发给同学，对方打开即练；做完自动对比成绩（异步 PK）</div>
      <div class="chips" id="shareSrcChips" style="margin-bottom:10px">
        <span class="chip on" data-src="last">最近一卷${LAST_PAPER ? `（${LAST_PAPER.ids.length}）` : "（暂无）"}</span>
        <span class="chip" data-src="wrong">错题（${wrongIds.length}）</span>
        <span class="chip" data-src="marks">收藏（${markIds.length}）</span>
      </div>
      <div class="field">
        <label for="shareTitle">题单标题</label>
        <input id="shareTitle" maxlength="40" placeholder="如：增长量高频 20 题">
      </div>
      <div class="field">
        <label for="shareAuthor">你的昵称</label>
        <input id="shareAuthor" maxlength="16" value="${esc(_nick())}">
      </div>
      <button class="btn btn-primary btn-block" id="shareGen">生成分享码</button>
      <div id="shareOut" style="margin-top:12px"></div>
    </div>

    <div class="card">
      <h3 class="sec">我分享过的题单</h3>
      ${mine.length ? mine.map(s => `
        <div class="share-row">
          <div>
            <div style="font-weight:600;font-size:calc(14px * var(--fs))">${esc(s.title || "未命名题单")}</div>
            <div class="muted" style="font-size:calc(12px * var(--fs))">${(s.ids || []).length} 题 · 被打开 ${s.plays || 0} 次</div>
          </div>
          <div style="display:flex;gap:8px;flex-shrink:0">
            <button class="btn btn-sm" data-open="${esc(s.code)}">打开</button>
            <button class="btn btn-sm" data-copy="${esc(s.code)}">复制</button>
          </div>
        </div>`).join("")
      : `<div class="muted" style="padding:10px 0;font-size:calc(13px * var(--fs))">还没有分享过题单</div>`}
    </div>`;

  let src = "last";
  $$("#shareSrcChips .chip").forEach(c => c.onclick = () => {
    $$("#shareSrcChips .chip").forEach(x => x.classList.remove("on"));
    c.classList.add("on");
    src = c.dataset.src;
  });

  $("#shareOpen").onclick = () => {
    const v = $("#shareCode").value.trim();
    if (!v) return toast("请先粘贴分享码");
    const code = v.includes("#") ? v.split("#").pop() : v.split("/").pop();
    location.hash = `#/share/${code}`;
  };

  $("#shareGen").onclick = async () => {
    let ids = [];
    if (src === "last") ids = LAST_PAPER ? LAST_PAPER.ids : [];
    else if (src === "wrong") ids = wrongIds;
    else ids = markIds;
    if (!ids.length) return toast(src === "last" ? "还没有做过卷子，先去组一卷" : "这一组是空的");
    const title = $("#shareTitle").value.trim() || "分享题单";
    const author = $("#shareAuthor").value.trim();
    _setNick(author);
    const btn = $("#shareGen");
    btn.disabled = true;
    try {
      const out = await api("/api/share/create", {
        ids, title, author,
        result: src === "last" && LAST_PAPER
          ? { total: LAST_PAPER.total, ok: LAST_PAPER.ok, ms: LAST_PAPER.ms } : null,
      });
      const url = `${_shareBase()}/#/share/${out.code}`;
      $("#shareOut").innerHTML = `
        <div class="share-out">
          <div class="muted" style="font-size:calc(13px * var(--fs))">已生成 · ${out.count} 题${out.result ? " · 已附带你的成绩（对方可 PK）" : ""}</div>
          <textarea class="share-code-box" readonly rows="3">${esc(url)}</textarea>
          <div class="cfg-inline" style="margin-top:8px;display:flex;gap:8px">
            <button class="btn btn-primary btn-sm" id="copyUrl" style="flex:1">复制链接</button>
            <button class="btn btn-sm" id="copyCode" style="flex:1">复制分享码</button>
          </div>
        </div>`;
      $("#copyUrl").onclick = () => _copyText(url, $("#copyUrl"));
      $("#copyCode").onclick = () => _copyText(out.code, $("#copyCode"));
    } catch (e) { toast("生成失败：" + e.message); }
    btn.disabled = false;
  };

  $$("[data-open]").forEach(b => b.onclick = () => (location.hash = `#/share/${b.dataset.open}`));
  $$("[data-copy]").forEach(b => b.onclick = () => _copyText(`${_shareBase()}/#/share/${b.dataset.copy}`, b));
}

boot();

/* ---------- 功能排版：移动端首页和分类中心 ---------- */
async function renderHome() {
  const seq = routeSeq;
  const res = await renderLearningSummary();
  if (!routeAlive(seq) || !res) return;
  const {s} = res;
  const take = sel => view.querySelector(sel);
  const setup = take("#setupCard"), countdown=take(".countdown"), daily=take(".daily-door:not(#bkGuide)"), backup=take("#bkGuide");
  const targetBox = take("#mHomeTarget");
  const cta=take("#homeCta");
  const drafts=[...view.querySelectorAll(".draft-resume")];
  const rec=take("#recGo"), grid=take(".entry-grid"), goal=take(".goal-panel");
  const links=take(".home-links"), data=take("#dataCard");
  const frame=document.createElement("div"); frame.className="study-home";
  /* 手机端首页只保留一块主线：主操作 → 今日安排/热身 → 主入口 → 常用四格 → 今日目标/概况 → 折叠数据 → 次级链接。
     所有节点都从 renderLearningSummary 搬过来，绑定的事件与 id 不变。 */
  frame.innerHTML=`<div data-slot="target"></div><div data-slot="cta"></div>
    <div class="study-section-head"><h2>今天先学什么</h2><a href="#/plan">学习计划 →</a></div>
    <div data-slot="countdown"></div><div data-slot="daily"></div><div data-slot="resume"></div>
    <div data-slot="rec"></div><div data-slot="grid"></div><div data-slot="goal"></div>
    <section class="card">
      <div class="study-section-head"><h3>今日概况</h3><a href="#/reports">报告 →</a></div>
      <div class="study-home-stats"><div><b>${s.today_answers}<small>题</small></b><span>今日作答</span></div><div><b>${Math.round((s.today_focus||0)/60)}<small>分钟</small></b><span>今日专注</span></div></div>
      <p class="study-muted">连续学习 ${s.streak} 天 · 待处理错题 ${s.wrong_count} 道</p>
    </section>
    <div data-slot="data"></div><div data-slot="links"></div><div data-slot="setup"></div><div data-slot="backup"></div>`;
  const put=(key,node)=>{if(node)frame.querySelector(`[data-slot="${key}"]`).append(node);};
  put("target",targetBox);
  put("cta",cta);
  put("countdown",countdown); if(daily && daily!==backup)put("daily",daily);
  drafts.forEach(d=>put("resume",d));
  put("rec",rec); put("grid",grid); put("goal",goal);
  put("data",data); put("links",links); put("setup",setup); put("backup",backup);
  view.replaceChildren(frame);
  if (targetBox && window.__mExamTargets && window.__mExamTargets.catalog) {
    ExamTarget.bindBar(window.__mExamTargets.catalog, window.__mExamTargets.current,
      () => { if (typeof route === "function") route(); else renderHome(); });
  }
}

function renderMobileCenter(kind) {
  const titles={knowledge:["知识资料","公式、考点和时政，按内容查找。"],reports:["学习报告","回顾做题记录，了解学习节奏。"],manage:["题库管理","检索题目、维护题源与处理疑点。"]};
  view.innerHTML=StudyLayout.header(...titles[kind])+StudyLayout.cards(kind,true);
  if(kind==="knowledge")view.insertAdjacentHTML("beforeend",`<a class="entry" href="#/kb"><span class="et"><b>知识点综合</b><small>政治理论 / 常识判断 / 思维导图，按模块整理并支持全文搜索</small></span><span class="go">›</span></a>`);
  if(kind==="reports")view.insertAdjacentHTML("beforeend",`<a class="entry" href="#/summary"><span class="et"><b>学习总览与今日报告</b><small>称号、连对、累计统计与报告导出</small></span><span class="go">›</span></a>`);
  if(kind==="manage")view.insertAdjacentHTML("beforeend",`<div class="study-quick-grid"><a href="#/mydocs"><b>我的题库</b><small>导入的私有题目</small></a><a href="#/settings"><b>设置与数据</b><small>备份、同步与热更新</small></a><a href="#/all"><b>全部功能</b><small>完整目录</small></a></div>`);
}
async function renderReviewCenter(){
  view.innerHTML=StudyLayout.header("复习巩固","先复习到期内容，再巩固薄弱考点。",true)+`<div id="rvCenterBody"><div class="card"><p class="muted">正在读取今日到期队列…</p></div></div>`;
  const body=$("#rvCenterBody");
  const draw=async()=>{
    if(!body||!body.isConnected)return;
    body.innerHTML=`<div class="card" aria-busy="true"><p class="muted">正在读取今日到期队列…</p></div>`;
    let rv,cards,weak;
    try{
      [rv,cards,weak]=await Promise.all([
        api("/api/reviews"),api("/api/due-cards"),api("/api/essay/weak?due_only=1&limit=1"),
      ]);
    }catch(e){
      if(!body.isConnected)return;
      body.innerHTML=`<div class="card"><h3>今日到期加载失败</h3><p class="muted">${esc((e&&e.message)||"请稍后重试")}</p><button class="btn btn-primary btn-block" id="rvCenterRetry">重试</button></div>`;
      const rb=$("#rvCenterRetry");if(rb)rb.onclick=draw;
      return;
    }
    if(!body.isConnected)return;
    const dueWrong=(rv.items||[]).length;
    const dueCards=(cards.items||[]).length;
    const dueWeak=Number(((weak&&weak.summary)||{}).due||0);
    const total=dueWrong+dueCards+dueWeak;
    const done=reviewDoneToday();
    const head=total>0?`共 ${total} 项待复习`:(done?"今日复习已完成":"今天没有到期任务");
    const desc=total>0?`共 ${total} 项到期，按自己的节奏逐项清理。`:(done?"今天的到期内容已处理完，有新错题会自动进入复习计划。":"保持节奏，做新题错题都会自动进入复习计划。");
    const q=(href,label,num,unit,hint)=>`<a class="due-queue${num>0?" has-due":""}" href="${href}">
      <span class="due-queue-label">${esc(label)}</span><b class="due-queue-num">${num}</b><small>${esc(unit)} · ${esc(hint)}</small></a>`;
    body.innerHTML=`<div class="study-section-head"><h2>今日到期</h2>${total>0?`<span class="study-muted">共 ${total} 项</span>`:""}</div>
      ${total===0?`<section class="card study-resume" id="dueSummary"><div><h2>${esc(head)}</h2><p class="study-muted">${esc(desc)}</p></div></section>`:`<p class="study-muted" style="margin:-6px 0 10px">${esc(desc)}</p>`}
      <div class="due-queues">
        ${q("#/review","到期错题",dueWrong,"道","按记忆曲线到期")}
        ${q("#/cards","到期词卡",dueCards,"张","翻面自评更新排期")}
        ${q("#/review/weak","申论失分点",dueWeak,"条","补写并自评")}
      </div>
      <div class="study-section-head"><h2>复习工具</h2></div>
      ${StudyLayout.cards("review",true,["review","cards"])}`;
  };
  await draw();
}
async function renderTrainingCenter(tab){
  const seq = routeSeq;
  if(!["xingce","essay","interview","share"].includes(tab))tab="xingce";
  if(tab!=="xingce"){
    view.innerHTML=StudyLayout.header("练习中心","选择训练科目，按自己的节奏开始练习。",true)+StudyLayout.tabs(tab,true)+StudyLayout.cards(tab,true);return;
  }
  await renderPractice();
  if (!routeAlive(seq)) return;   // 已切走：不搬运新页面的节点
  const nodes=[...view.children];
  const frame=document.createElement("div");
  frame.innerHTML=`${StudyLayout.header("练习中心","选择训练科目，按自己的节奏开始练习。",true)}${StudyLayout.tabs(tab,true)}
    <div data-slot="target"></div>
    <div data-slot="draft"></div>
    <section class="card practice-quick" id="quickPractice">
      <h2>快速练习</h2>
      <p class="study-muted" id="quickDesc">智能 · 全部模块 · 10 题 · 不限时</p>
      <div class="practice-quick-btns">
        <button class="btn btn-primary" id="quickGo" type="button">快速练习</button>
        <button class="btn" id="examQuickGo" type="button">真题套卷</button>
      </div>
      <div id="quickMsg" class="practice-quick-msg" role="status" aria-live="polite"></div>
    </section>
    <h2 class="sec">专项训练</h2>${StudyLayout.cards("xingce",true,["paper"])}
    <details class="study-fold" id="customPaperFold"><summary>自定义组卷</summary><div data-slot="free"></div></details>
    <details class="study-fold" id="tplFold"><summary>真实配比模考（模板组卷）</summary><div id="mTplBox" class="card"></div></details>
    <details class="study-fold" id="examFold"><summary>真题套卷选择与搜索</summary><div data-slot="exam"></div></details>
    <details class="study-fold"><summary>考点正确率热力墙</summary><div data-slot="heat"></div></details>
    <details class="study-fold"><summary>判断考点与列式题型</summary><div data-slot="topics"></div></details>`;
  for(const node of nodes){
    const slot=node.id==="reserveCard"?"exam":node.id==="mPracticeTarget"?"target":node.classList.contains("draft-resume")?"draft":node.querySelector("#pGo")?"free":node.querySelector("#examGo")?"exam":node.querySelector(".heat-row")?"heat":"topics";
    frame.querySelector(`[data-slot="${slot}"]`).append(node);
  }
  view.replaceChildren(frame);
  const tgt = window.__mExamTargets || {};
  const targetCatalog = tgt.catalog, targetCurrent = tgt.current || {};
  const primaryTarget = targetCurrent.primary || "shiye_c";
  const targetScope = (primaryTarget === "guokao" || primaryTarget === "neimenggu")
    ? primaryTarget : "";
  const targetPaper = targetScope ? (((targetCurrent.papers || {})[targetScope]) || "") : "";
  const quickDesc = $("#quickDesc");
  if (quickDesc && targetCatalog) {
    quickDesc.textContent = `智能 · 全部模块 · 10 题 · 不限时 · 当前目标 ${ExamTarget.label(targetCatalog, targetCurrent, primaryTarget)}`;
  }
  let quickBusy=false;
  const qbtn=$("#quickGo"),qmsg=$("#quickMsg");
  if(qbtn)qbtn.onclick=async()=>{
    if(quickBusy)return;
    quickBusy=true;
    const old=qbtn.textContent;
    qbtn.disabled=true;qbtn.textContent="组卷中…";
    if(qmsg)qmsg.textContent="";
    try{
      const r=await api("/api/paper/adaptive",{
        module:"",kaodian:"",n:10,target:targetScope,paper:targetPaper,
      });
      if(!r.ids.length){
        if(qmsg)qmsg.textContent=targetScope
          ? "当前目标范围暂无可用真题：可切换目标、使用「拓展联考」或到自定义组卷调整模块"
          : "题库暂无可用真题，请到自定义组卷调整模块或题量";
        toast("题库暂无可用真题");
        return;
      }
      runPaper(r.ids,{title:`快速练习 · 智能 10 题${targetScope ? " · " + ExamTarget.label(targetCatalog, targetCurrent, primaryTarget) : ""}`});
    }catch(e){
      if(qmsg)qmsg.textContent="组卷失败，请重试";
      toast("组卷失败："+e.message);
    }finally{
      quickBusy=false;
      if(qbtn.isConnected){qbtn.disabled=false;qbtn.textContent=old;}
    }
  };
  const ebtn=$("#examQuickGo");
  if(ebtn)ebtn.onclick=()=>{
    const fold=$("#examFold");
    if(fold){fold.open=true;fold.scrollIntoView({block:"nearest"});}
    const q=$("#examQuery");
    if(q){try{q.focus({preventScroll:true});}catch(e){q.focus();}}
  };

  // EXAM-P0 移动端模板入口：按当前目标展示各卷别配比按钮，结果与缺口写入 mTplMsg
  const tplBox = $("#mTplBox");
  if (tplBox && targetCatalog) {
    const tplTemplates = targetCatalog.templates || [];
    const tmap = Object.fromEntries((targetCatalog.targets || []).map(t => [t.id, t]));
    const ids = [];
    if (targetCurrent.primary) ids.push(targetCurrent.primary);
    if (targetCurrent.secondary && !ids.includes(targetCurrent.secondary)) ids.push(targetCurrent.secondary);
    if (!ids.length) ids.push("shiye_c");
    const btns = [];
    ids.forEach(tid => {
      const t = tmap[tid]; if (!t) return;
      (t.papers || []).forEach(p => {
        const tpls = tplTemplates.filter(x => x.target === tid && x.paper === p.id)
          .sort((a, b) => String(b.year).localeCompare(String(a.year)));
        const tpl = tpls[0];
        if (!tpl) {
          btns.push(`<button class="btn btn-block tpl-btn" type="button" data-target="${esc(tid)}" data-paper="${esc(p.id)}" data-year="" data-empty="1" style="margin-bottom:8px">${esc(t.name)} · ${esc(p.short)}（规则待核对）</button>`);
        } else {
          const ty = ((targetCurrent.years || {})[tid]) || t.rule_year || tpl.year;
          btns.push(`<button class="btn btn-block tpl-btn" type="button" data-target="${esc(tid)}" data-paper="${esc(p.id)}" data-year="${esc(ty)}" style="margin-bottom:8px">${esc(t.name)} · ${esc(p.short)} · ${tpl.total}题/${tpl.minutes}分钟</button>`);
        }
      });
    });
    tplBox.innerHTML = `${btns.join("")}<div id="mTplMsg" class="muted" role="status" aria-live="polite" style="font-size:calc(12px * var(--fs));line-height:1.65"></div>`;
    tplBox.querySelectorAll(".tpl-btn").forEach(b => b.onclick = async () => {
      const msg = $("#mTplMsg");
      if (b.dataset.empty) {
        if (msg) msg.textContent = "该目标暂无匹配的配比规则（规则待核对），请使用自定义组卷。";
        return;
      }
      b.disabled = true;
      try {
        const res = await api("/api/exam-template", {
          target: b.dataset.target, paper: b.dataset.paper,
          year: b.dataset.year || "",
        });
        const bits = [];
        if (res.source_label) bits.push(`来源：${res.source_label}`);
        if (res.target_year) bits.push(`目标年度 ${res.target_year}`);
        if (res.year && res.target_year && res.year !== res.target_year) bits.push(`按 ${res.year} 年配比`);
        if (res.verified === false && res.note) bits.push(res.note);
        if (res.lack && res.lack.length) bits.push(`缺口：${res.lack.join("、")}`);
        if (!res.ok) {
          if (msg) msg.textContent = `${res.error || "模板生成失败"}${bits.length ? " · " + bits.join(" · ") : ""}`;
          toast("当前目标 / 年度暂无可组卷题目");
          return;
        }
        if (!res.ids || !res.ids.length) {
          if (msg) msg.textContent = res.error || "题库中可用真题不足，无法组卷";
          return;
        }
        if (res.lack && res.lack.length) bits.push(`已等比缩减为 ${res.ids.length} 题 / ${res.minutes} 分钟`);
        if (msg) msg.textContent = `${res.name}：${bits.join(" · ")}`;
        runPaper(res.ids, { title: `${res.name} · 模拟组卷`, minutes: res.minutes, examMode: true });
      } catch (e) {
        if (msg) msg.textContent = "模板生成失败：" + ((e && e.message) || "请稍后重试");
      } finally {
        b.disabled = false;
      }
    });
  }
}

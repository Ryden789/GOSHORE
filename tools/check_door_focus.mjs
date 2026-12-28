// GOSHORE · 每日一题可选热身 + 操作速记条关闭焦点校验
//
// 设计调整（docs/02-设计/双端页面优化设计.md）：
//   - 每日一题改为可选热身：不再拦截学习页面，首页提供「抽今日一题」与「今天跳过」；
//   - 操作速记条改为首次进入答题场景时出现，关闭按钮用原生 button 且关闭后恢复焦点；
//   - 保留原有每日一题抽题接口与参数。
// 静态契约（本文件）+ 浏览器实测（scripts/e2e_mobile.py）双层守着。
//
// 用法：node tools/check_door_focus.mjs
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const M_JS = path.join(ROOT, "static", "m", "m.js");
const M_SRC = fs.readFileSync(M_JS, "utf8").replace(/\r\n/g, "\n");

const problems = [];
let checks = 0;
function ok(cond, msg) { checks++; if (!cond) problems.push(msg); }
function has(hay, needle, msg) {
  ok(String(hay).includes(needle), `${msg}（找不到 ${JSON.stringify(needle)}）`);
}
function hasNot(hay, needle, msg) {
  ok(!String(hay).includes(needle), `${msg}（不该出现 ${JSON.stringify(needle)}）`);
}
function extractBraced(src, header) {
  const i = src.indexOf(header);
  if (i < 0) return null;
  const start = src.indexOf("{", i);
  if (start < 0) return null;
  let depth = 0;
  for (let k = start; k < src.length; k++) {
    if (src[k] === "{") depth++;
    else if (src[k] === "}") { depth--; if (depth === 0) return src.slice(i, k + 1); }
  }
  return null;
}

const ROUTE = extractBraced(M_SRC, "function route(");
ok(ROUTE !== null, "抽不到 function route(");
const ROUTE_SRC = ROUTE || "";
const SUMMARY = extractBraced(M_SRC, "async function renderLearningSummary(");
ok(SUMMARY !== null, "抽不到 async function renderLearningSummary(");
const SUMMARY_SRC = SUMMARY || "";
const HINT = extractBraced(M_SRC, "function mountHintBar(");
ok(HINT !== null, "抽不到 function mountHintBar(");
const HINT_SRC = HINT || "";
const CLEAR = extractBraced(M_SRC, "function clearHintBar(");
ok(CLEAR !== null, "抽不到 function clearHintBar(");
const CLEAR_SRC = CLEAR || "";

/* ---------------- A 每日一题可选热身 ---------------- */

hasNot(M_SRC, "DAILY_LOCKED", "A1 不应再保留受限路由集合");
hasNot(M_SRC, "dailyDoorPrompt", "A1 不应再保留拦截弹窗");
hasNot(ROUTE_SRC, "DAILY_DONE === false", "A2 路由守卫不应再按每日一题未完成拦截");
hasNot(ROUTE_SRC, 'location.hash = "#/home"', "A2 路由不应再因每日一题未完成跳回首页");
has(SUMMARY_SRC, 'id="dailyGo"', "A3 首页应保留「抽今日一题」入口");
has(SUMMARY_SRC, 'id="dailySkip"', "A3 首页应提供「今天跳过」入口");
has(SUMMARY_SRC, 'api("/api/paper", { n: 1 })', "A4 每日一题仍复用现有抽题接口与参数");
has(SUMMARY_SRC, 'runPaper(r.ids, { title: "每日一题", daily: true })', "A4 每日一题仍走现有做题与结算流程");
has(M_SRC, 'Pref.set("dskip", todayStr())', "A5 跳过需记录当天 dskip 偏好");

/* ---------------- B 操作速记条：首次进入答题场景 + 可关闭 + 焦点恢复 ---------------- */

hasNot(M_SRC, "  mountHintBar();\n  // N2 学习提醒", "B1 boot() 不应再一启动就挂载速记条");
has(M_SRC, 'bar.innerHTML = `<span>操作速记：点选项直接判分 → 自动下一题　·　蒙的　·　跳过　·　计时暂停</span>', "B2 速记条文案保留");
has(HINT_SRC, 'type="button" class="hint-close" id="hintClose" aria-label="关闭操作速记"', "B2 关闭按钮必须是可键盘聚焦的原生 button 并带 aria-label");
has(HINT_SRC, 'Pref.set("hintseen", todayStr())', "B3 关闭后记录当天已看");
has(HINT_SRC, "clearHintBar()", "B3 关闭时移除速记条并清理 hint-on");
has(HINT_SRC, "opener.isConnected", "B4 关闭时优先把焦点还给原元素（仍在文档中）");
has(HINT_SRC, 'const v = document.getElementById("view");', "B4 原元素不可用时兜底聚焦主内容区");
has(HINT_SRC, "v.tabIndex = -1;", "B4 聚焦 main#view 前必须设 tabindex=-1");
has(CLEAR_SRC, 'document.querySelector(".hint-bar")', "B5 clearHintBar 需定位当前速记条");
has(CLEAR_SRC, 'classList.remove("hint-on")', "B5 clearHintBar 需清理 body.hint-on");
has(M_SRC, "function route() {\n  closeGuide(true);", "B6 route 入口保持原顺序");
has(ROUTE_SRC, "clearHintBar();", "B6 切页时收起速记条（不记为已看）");
has(M_SRC, "  mountHintBar();\n  }", "B7 进入答题场景（show）时挂载速记条");

/* ---------------- C 篡改自检 ---------------- */

const CUT = 'v.tabIndex = -1;';
ok(HINT_SRC.includes(CUT), "C0 篡改样本定位失败");
const tampered = HINT_SRC.split(CUT).join("");
ok(!tampered.includes(CUT), "C1 篡改自检：删掉主内容兜底焦点后 B4 必须失败");

/* ---------------- 报告 ---------------- */

if (problems.length) {
  console.error(`\n✗ check_door_focus：${problems.length} 项不通过（共 ${checks} 项断言）\n`);
  problems.forEach((p, i) => console.error(`  ${i + 1}. ${p}\n`));
  process.exit(1);
}
console.log(`✓ check_door_focus：${checks} 项断言全通过（每日一题可选热身 + 速记条关闭焦点）`);
